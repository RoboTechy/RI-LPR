import os
import threading
from pathlib import Path

import cv2
import numpy as np
import matplotlib.pyplot as plt
import torch
from ultralytics import YOLO

# CPU use: every camera thread has its own model sessions, and by default each
# session starts a thread pool as big as the machine (20 cores here) whose
# threads then spin while waiting for work. Six cameras made the worker burn
# ~10 cores around the clock and starved the video readers (all six streams
# timing out together). So each ONNX session gets a small pool that does not
# spin; the PyTorch vehicle detector's pools are limited by OMP_NUM_THREADS /
# OMP_WAIT_POLICY in docker-compose.yml. WORKER_INFERENCE_THREADS (default 2)
# sets the size.
INFERENCE_THREADS = max(1, int(os.environ.get("WORKER_INFERENCE_THREADS", "2")))


def _limit_onnxruntime_threads():
    import onnxruntime as ort

    original = ort.InferenceSession
    if getattr(original, "_ri_lpr_limited", False):
        return

    def limited(path_or_bytes, sess_options=None, *args, **kwargs):
        if sess_options is None:
            sess_options = ort.SessionOptions()
            sess_options.intra_op_num_threads = INFERENCE_THREADS
            sess_options.inter_op_num_threads = 1
            sess_options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        return original(path_or_bytes, sess_options, *args, **kwargs)

    limited._ri_lpr_limited = True
    limited.__wrapped__ = original
    ort.InferenceSession = limited


try:
    _limit_onnxruntime_threads()
except ImportError:  # onnxruntime not installed (e.g. a test box): nothing to limit
    pass

# Every active camera's polling thread (camera_worker.py's camera_loop(),
# one per line) AND the admin panel's on-demand "تست تشخیص پلاک" button
# (test_server.py) run in the SAME worker process. An earlier version of
# this file cached one YOLO instance per model GLOBALLY and shared it
# across every thread, serialized through a single lock to make that
# safe - but on a CPU-only box with 6 cameras polling concurrently, that
# lock meant only ONE thread could ever run inference at a time, process-
# wide, even though several CPU cores sat idle: each camera's RTSP read
# buffer (cv2.VideoCapture, which always returns its OLDEST buffered
# frame, not the newest) fell further and further behind while waiting
# its turn, which is almost certainly why detections felt slow again
# even after that fix. Models are cached per-THREAD instead now (each
# camera's own loop thread, and the test endpoint's own request thread,
# gets its own private model instances on first use) - no two threads
# ever touch the same model object, so no lock is needed at all, and
# cameras can genuinely run inference in parallel again.
_thread_local = threading.local()

def filter_boxes_by_class(boxes, cls_ids):
    """
    Filters the bounding boxes based on the specified class ID(s), e.g.
    cls_ids=2 for cars, or cls_ids=(2, 7) for cars and trucks (COCO ids).

    Args:
        boxes: A YOLO boxes object.
        cls_ids: A single class ID, or an iterable of class IDs, to keep.

    Returns:
        A list of xyxy tensors corresponding to the specified class ID(s).
    """
    if isinstance(cls_ids, (int, float)):
        cls_ids = [cls_ids]
    mask = torch.isin(boxes.cls, torch.tensor(cls_ids, device=boxes.cls.device))
    filtered_xyxy = boxes.xyxy[mask]
    return filtered_xyxy.cpu().tolist()

def straighten_skewed_rectangle(img):
    # written by chatGPT

    # Convert to grayscale
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)

    # Apply Canny edge detection
    edges = cv2.Canny(gray, 50, 150, apertureSize=3)

    # Detect lines using Hough Transform
    lines = cv2.HoughLinesP(edges, rho=1, theta=np.pi/180, threshold=100, minLineLength=100, maxLineGap=10)

    if lines is None or len(lines) < 2:
        print("Not enough lines found. returning the original image")
        return img

    # OpenCV <5 returns shape (N, 1, 4); OpenCV >=5 returns (N, 4) - normalize so
    # indexing below works either way.
    lines = lines.reshape(-1, 4)

    # Find the longest lines
    longest_lines = sorted(lines, key=lambda l: np.linalg.norm((l[2]-l[0], l[3]-l[1])), reverse=True)[:2]

    # Calculate angles of the longest lines
    angles = []
    for line in longest_lines:
        x1, y1, x2, y2 = line
        angle = np.degrees(np.arctan2(y2 - y1, x2 - x1))
        angles.append(angle)

    # Average the angles to get a more stable rotation estimate
    average_angle = np.mean(angles)

    # Rotate the image by the negative of the average angle
    height, width = img.shape[:2]
    center = (width // 2, height // 2)

    # Get the rotation matrix
    M = cv2.getRotationMatrix2D(center, average_angle, 1.0)

    # Calculate the size of the new image to include padding
    cos_theta = abs(M[0, 0])
    sin_theta = abs(M[0, 1])
    new_width = int((height * sin_theta) + (width * cos_theta))
    new_height = int((height * cos_theta) + (width * sin_theta))

    # Adjust the rotation matrix to account for translation
    M[0, 2] += (new_width / 2) - center[0]
    M[1, 2] += (new_height / 2) - center[1]

    # Perform the rotation and padding
    rotated_img = cv2.warpAffine(img, M, (new_width, new_height), borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))

    return rotated_img

def show_resized_images(resized_imgs, cropped_license_image):
    # draw the cropped license plate image
    plt.figure(figsize=(6, 6))
    plt.axis('off')
    plt.imshow(cropped_license_image)
    plt.show()

    plt.figure(figsize=(6,1/8*6))
    plt.title("License Plate Digits")
    plt.axis('off')
    for i in range(len(resized_imgs)):
        plt.subplot(1, len(resized_imgs), i+1)
        plt.axis('off')
        plt.imshow(resized_imgs[i], cmap='gray')
    plt.show()

DEFAULT_PLATE_MODEL_PATH = "models/ir_lpr_plate_detector.pt"
FALLBACK_PLATE_MODEL_PATH = "yolo11_anpr_ghd.pt"
DEFAULT_CHAR_MODEL_PATH = "models/ir_lpr_char_detector.pt"

# Iranian plates: 2 digits, 1 letter, 3 digits, 2 digits (8 characters,
# left to right) - e.g. 12 الف 345 67. read_plate() treats anything else
# (wrong character count, letter in the wrong slot, a digit where the
# letter belongs) as an untrustworthy read, not a plate to act on.
PLATE_LENGTH = 8
LETTER_POSITION = 2

def _get_char_detector(char_model_path):
    if getattr(_thread_local, "char_detector", None) is None:
        _thread_local.char_detector = YOLO(char_model_path)
    return _thread_local.char_detector


# Generic (COCO-trained) detector used only to find "where's the vehicle"
# - cached the same way as the other models below (was being reloaded
# from disk on every single call before this fix, which dominated the
# per-frame processing time badly enough to cause noticeable end-to-end
# delay for a production worker polling every few seconds).
def _get_vehicle_detector():
    if getattr(_thread_local, "vehicle_detector", None) is None:
        _thread_local.vehicle_detector = YOLO("yolo11n.pt")
    return _thread_local.vehicle_detector


# COCO class ids this pipeline looks for as "the vehicle" in a photo.
# car=2, truck=7, bus=5. Not motorcycle(3) - not needed for this project.
# bus is included because the generic detector misclassifies some
# flat-fronted cab-over cargo trucks as "bus" (confirmed on real photos) -
# this project only cares about reading plates, not the vehicle type, so
# a genuine bus getting through here too is harmless.
VEHICLE_CLASS_IDS = (2, 5, 7)
# With a lane region, how many vehicles (biggest first) to look for an
# in-region plate on - each costs one plate-detector run.
MAX_VEHICLES_TRIED = 4


# A truck standing in front of the barriers has its plate at a height that
# depends on the truck (a cab-over FAW's is much higher than a bonneted
# truck's), so a border on the plate's height alone cannot fit them all. A
# vehicle whose BOTTOM edge is well below the barrier tops - its wheels on
# this side of the barrier, which a truck on another lane behind the barrier
# never shows - is accepted whatever the height of its plate. The "foot"
# region is the plate region moved down by this much of the frame height.
FOOT_OFFSET = 0.14
# Plates tried per vehicle when the first one does not read: the plate
# detector can also report a headlamp or a sticker as a plate.
MAX_PLATE_CANDIDATES = 3
_foot_regions = {}


def _foot_region(lane_region):
    key = tuple(tuple(point) for point in lane_region)
    region = _foot_regions.get(key)
    if region is None:
        points = np.asarray(lane_region, dtype=np.float32).copy()
        movable = points[:, 1] < 1.0
        points[movable, 1] = np.minimum(points[movable, 1] + FOOT_OFFSET, 1.0)
        _foot_regions[key] = region = points
    return region


class PlateOutsideRegion(ValueError):
    """A plate WAS found, but outside the lane's region. Only raised when the
    caller asks for it (report_rejected=True - the admin panel's test page,
    to draw where the plate is); `boxes` are (xmin, ymin, xmax, ymax) in the
    full frame."""

    def __init__(self, message, boxes):
        super().__init__(message)
        self.boxes = boxes


# A vehicle whose box does not touch a lane's region at all cannot carry a
# plate inside it, so it is skipped without running the plate detector (and
# the slow general-purpose fallback behind it) on it. Checked on a coarse
# mask of the region, built once per region.
_REGION_MASK_SIZE = (160, 90)  # width, height
_region_masks = {}


def _region_mask(lane_region):
    key = tuple(tuple(point) for point in lane_region)
    mask = _region_masks.get(key)
    if mask is None:
        width, height = _REGION_MASK_SIZE
        mask = np.zeros((height, width), np.uint8)
        points = np.rint(np.asarray(lane_region, dtype=np.float64) * (width - 1, height - 1)).astype(np.int32)
        cv2.fillPoly(mask, [points], 1)
        _region_masks[key] = mask
    return mask


def _box_touches_region(mask, box, width, height):
    """True if the (xmin, ymin, xmax, ymax) pixel box overlaps the region
    (slightly generous - rounds outwards)."""
    mask_height, mask_width = mask.shape
    x1 = max(int(box[0] / width * mask_width), 0)
    x2 = min(int(box[2] / width * mask_width) + 1, mask_width)
    y1 = max(int(box[1] / height * mask_height), 0)
    y2 = min(int(box[3] / height * mask_height) + 1, mask_height)
    return x2 > x1 and y2 > y1 and bool(mask[y1:y2, x1:x2].any())

# General-purpose (not Iran-specific) plate detector, used only as a
# fallback - see _detect_plate_box(). A rectangular plate looks roughly
# the same shape on any vehicle/country, so this generalizes to vehicle
# types ir_lpr_plate_detector.pt never saw (e.g. trucks - IR-LPR training
# data was passenger cars only) without needing new training data.
GENERAL_PLATE_MODEL_NAME = "yolo-v9-t-384-license-plate-end2end"


def _get_general_plate_detector():
    if getattr(_thread_local, "general_plate_detector", None) is None:
        from open_image_models.detection.factory import create_detector
        _thread_local.general_plate_detector = create_detector(GENERAL_PLATE_MODEL_NAME)
    return _thread_local.general_plate_detector


def _get_plate_detector(plate_model_path):
    # one cached YOLO instance per distinct plate_model_path seen, per thread
    if not hasattr(_thread_local, "plate_detectors"):
        _thread_local.plate_detectors = {}
    if plate_model_path not in _thread_local.plate_detectors:
        _thread_local.plate_detectors[plate_model_path] = YOLO(plate_model_path)
    return _thread_local.plate_detectors[plate_model_path]


def _detect_plate_boxes(cropped_vehicle_image, plate_model_path, accept_box=None, limit=1):
    """The plate boxes (xmin, ymin, xmax, ymax in cropped_vehicle_image) that
    pass accept_box, best first, at most `limit`; [] if none. The plate
    detector's own results come first; only when none of them is acceptable
    does the slower general-purpose detector get a go."""
    if not Path(plate_model_path).exists():
        print(f"{plate_model_path} not found, falling back to {FALLBACK_PLATE_MODEL_PATH}")
        plate_model_path = FALLBACK_PLATE_MODEL_PATH
    model = _get_plate_detector(plate_model_path)
    results = model(cropped_vehicle_image, verbose=False)
    found = []
    for detection in results[0].boxes:
        box = detection.xyxy[0].cpu().numpy()
        if accept_box is None or accept_box(box):
            found.append(box)
            if len(found) >= limit:
                return found
    if found:
        return found

    print(f"{plate_model_path} found no plate, trying general-purpose fallback detector "
          f"(handles vehicle types it wasn't trained on, e.g. trucks)")
    detections = _get_general_plate_detector().predict(cropped_vehicle_image)
    for detection in sorted(detections or [], key=lambda d: d.confidence, reverse=True):
        bounds = detection.bounding_box
        box = np.array([bounds.x1, bounds.y1, bounds.x2, bounds.y2], dtype=float)
        if accept_box is None or accept_box(box):
            found.append(box)
            if len(found) >= limit:
                break
    return found


def _detect_plate_box(cropped_vehicle_image, plate_model_path, accept_box=None):
    """Return the plate's (xmin, ymin, xmax, ymax) in cropped_vehicle_image, or None if not found."""
    boxes = _detect_plate_boxes(cropped_vehicle_image, plate_model_path, accept_box, limit=1)
    return boxes[0] if boxes else None


def detect_and_crop_plate(image_name, debug=False, show=False, prefix="image",
                           plate_model_path=DEFAULT_PLATE_MODEL_PATH,
                           return_vehicle_crop=False, return_boxes=False, lane_region=None, report_rejected=False,
                           candidates_out=None):
    """Detect the car/truck, then the plate within it, and return the cropped plate image (RGB).

    Split out of extract_digits() so other pipelines (e.g. a character
    detector that runs directly on the plate crop) can reuse this first
    half without the segmentation/classification steps that follow it.

    return_vehicle_crop=True also returns the cropped vehicle image, as
    (plate_crop, vehicle_crop) - both images are wanted for the
    production audit log (see read_plate()), not just the plate.

    return_boxes=True also returns (vehicle_box, plate_box), both as
    (xmin, ymin, xmax, ymax) in the ORIGINAL image's coordinate space
    (not the vehicle crop's) - so both can be drawn directly on the
    full, uncropped frame, as the admin panel's per-camera connection
    test does. Appended after vehicle_crop if both are requested.
    """
    # find the biggest car/truck in the image
    yolo_model = _get_vehicle_detector()
    car_results = yolo_model(image_name, verbose=False)
    car_boxes = filter_boxes_by_class(car_results[0].boxes, VEHICLE_CLASS_IDS)
    img = cv2.imread(image_name)
    img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

    if len(car_boxes) == 0:
        raise ValueError("No cars or trucks detected in the image.")

    # biggest first
    sorted_car_boxes = sorted(car_boxes, key=lambda x: abs(x[2] - x[0]) * abs(x[3] - x[1]), reverse=True)

    # detect the license plate in the cropped car image
    # (retrained on the IR-LPR dataset - see models/README.md; falls back
    # to the original small-dataset weights if that model isn't present,
    # then to a general-purpose detector if even that finds nothing)
    car_bbox = cropped_car_image = license_box = None
    plate_boxes = []
    wanted = MAX_PLATE_CANDIDATES if candidates_out is not None else 1
    if lane_region is None:
        car_bbox = sorted_car_boxes[0]
        cropped_car_image = img[int(car_bbox[1]):int(car_bbox[3]), int(car_bbox[0]):int(car_bbox[2])]
        plate_boxes = _detect_plate_boxes(cropped_car_image, plate_model_path, limit=wanted)
        license_box = plate_boxes[0] if plate_boxes else None
    else:
        # The lane region is where a line's PLATE has to be - not where
        # the truck is. A vehicle counts if (and only if) a plate on it
        # sits inside the region, wherever the rest of the truck is, so a
        # truck standing short of, or partly beyond, the usual spot is
        # still read, and a truck on another line whose plate is outside
        # is ignored. Biggest vehicles are tried first, a few at most.
        height, width = img.shape[:2]
        region = np.asarray(lane_region, dtype=np.float32)

        foot_region = _foot_region(lane_region)

        def inside(x, y):
            return cv2.pointPolygonTest(region, (float(x) / width, float(y) / height), False) >= 0

        def foot_inside(x, y):
            return cv2.pointPolygonTest(foot_region, (float(x) / width, float(y) / height), False) >= 0

        mask = _region_mask(lane_region)
        touching = [box for box in sorted_car_boxes if _box_touches_region(mask, box, width, height)]
        vehicle_in_lane = False
        for candidate in touching[:MAX_VEHICLES_TRIED]:
            x1, y1 = max(int(candidate[0]), 0), max(int(candidate[1]), 0)
            x2, y2 = int(candidate[2]), int(candidate[3])
            crop = img[y1:y2, x1:x2]
            if crop.size == 0:
                continue
            # the old rule (where the truck's bottom edge is) now only
            # tells a vehicle whose plate can't be seen apart from no
            # vehicle at all - see camera_worker's presence tracking
            bottom_center = ((candidate[0] + candidate[2]) / 2, min(float(candidate[3]), height - 1))
            feet_in_lane = foot_inside(*bottom_center)
            if feet_in_lane or inside(*bottom_center):
                vehicle_in_lane = True

            def acceptable(box, x1=x1, y1=y1, feet_in_lane=feet_in_lane):
                # wheels on this side of the barrier: any plate on the
                # vehicle will do; otherwise the plate itself has to be
                # inside the region
                return feet_in_lane or inside((box[0] + box[2]) / 2 + x1, (box[1] + box[3]) / 2 + y1)

            found = _detect_plate_boxes(crop, plate_model_path, accept_box=acceptable, limit=wanted)
            if found:
                car_bbox = np.array([x1, y1, x2, y2], dtype=float)
                cropped_car_image = crop
                plate_boxes = found
                license_box = found[0]
                break
        if license_box is None:
            if report_rejected:
                found = []
                for candidate in touching[:MAX_VEHICLES_TRIED]:
                    x1, y1 = max(int(candidate[0]), 0), max(int(candidate[1]), 0)
                    crop = img[y1:int(candidate[3]), x1:int(candidate[2])]
                    if crop.size == 0:
                        continue
                    box = _detect_plate_box(crop, plate_model_path)
                    if box is not None:
                        found.append([float(box[0]) + x1, float(box[1]) + y1, float(box[2]) + x1, float(box[3]) + y1])
                if found:
                    raise PlateOutsideRegion("A license plate was found, but it is outside the lane border.", found)
            if vehicle_in_lane:
                raise ValueError("No license plate detected in the cropped vehicle image.")
            raise ValueError("No cars or trucks detected whose license plate is inside the lane region.")

    if license_box is None:
        raise ValueError("No license plate detected in the cropped vehicle image.")

    img_drawn = cv2.rectangle(cropped_car_image.copy(), (int(license_box[0]), int(license_box[1])), (int(license_box[2]), int(license_box[3])), (255, 255, 0), 3)

    if debug:
        plt.figure(figsize=(10, 10))
        plt.axis('off')
        plt.imshow(img_drawn)
        plt.title("Detect the License Plate")
        plt.savefig(f"{prefix}_license_plate_bbox.png", bbox_inches='tight')
        if show:
            plt.show()

    # Crop the image based on the bounding box
    cropped_license_image = cropped_car_image[int(license_box[1]):int(license_box[3]), int(license_box[0]):int(license_box[2])]

    if debug:
        plt.figure(figsize=(10, 10))
        plt.axis('off')
        plt.imshow(cropped_license_image)
        plt.title("Cropped License Plate Image")
        plt.savefig(f"{prefix}_cropped_license_plate_image.png", bbox_inches='tight')
        if show:
            plt.show()

    if candidates_out is not None:
        # every plate worth trying on this vehicle, best first, as the same
        # 4-tuple a return_vehicle_crop + return_boxes call gives for one
        for box in plate_boxes:
            candidates_out.append((
                cropped_car_image[int(box[1]):int(box[3]), int(box[0]):int(box[2])],
                cropped_car_image,
                car_bbox,
                (float(box[0]) + float(car_bbox[0]), float(box[1]) + float(car_bbox[1]),
                 float(box[2]) + float(car_bbox[0]), float(box[3]) + float(car_bbox[1])),
            ))

    if return_boxes:
        plate_box_full = (
            float(license_box[0]) + float(car_bbox[0]),
            float(license_box[1]) + float(car_bbox[1]),
            float(license_box[2]) + float(car_bbox[0]),
            float(license_box[3]) + float(car_bbox[1]),
        )

    if return_vehicle_crop and return_boxes:
        return cropped_license_image, cropped_car_image, car_bbox, plate_box_full
    if return_vehicle_crop:
        return cropped_license_image, cropped_car_image
    if return_boxes:
        return cropped_license_image, car_bbox, plate_box_full
    return cropped_license_image


def extract_digits(image_name, min_area=0.005, max_area=0.05, debug=False, show=False, prefix="image",
                    plate_model_path=DEFAULT_PLATE_MODEL_PATH):
    cropped_license_image = detect_and_crop_plate(
        image_name, debug=debug, show=show, prefix=prefix, plate_model_path=plate_model_path)

    # straighten the license plate image
    straight_license_plate_img = straighten_skewed_rectangle(cropped_license_image)

    if debug:
        plt.figure(figsize=(10, 10))
        plt.axis('off')
        plt.imshow(straight_license_plate_img)
        plt.title("Aligned License Plate Image")
        plt.savefig(f"{prefix}_straight_license_plate_image.png", bbox_inches='tight')
        if show:
            plt.show()


    # thresholding
    img_gray = cv2.cvtColor(straight_license_plate_img, cv2.COLOR_RGB2GRAY)

    # improve the contrast using CLAHE
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8,8))
    img_gray = clahe.apply(img_gray)

    # thresh = cv2.adaptiveThreshold(img_gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 5)
    ret, thresh = cv2.threshold(img_gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    # opening
    # kernel = np.ones((3,3), np.uint8)
    # opening = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel)
    # thresh = opening
    # ret, thresh = cv2.threshold(img_gray, 80, 255, cv2.THRESH_BINARY_INV)

    # plt.title("img_gray")
    # plt.imshow(img_gray, cmap='gray')
    # plt.show()
    # plt.title("Thresholding")
    # plt.imshow(thresh, cmap='gray')
    # plt.show()

    if debug:
        plt.figure(figsize=(10, 10))
        plt.axis('off')
        plt.imshow(thresh, cmap='gray')
        plt.title("Thresholded License Plate Image")
        plt.savefig(f"{prefix}_thresh_license_plate_image.png", bbox_inches='tight')
        if show:
            plt.show()

    img = thresh.copy()

    # connected components
    numLabels, labels, stats, centroids = cv2.connectedComponentsWithStats(img, 8, cv2.CV_32S)
    digits_imgs = []
    digits_x = []
    for i in range(0, numLabels):
        x = stats[i, cv2.CC_STAT_LEFT]
        y = stats[i, cv2.CC_STAT_TOP]
        w = stats[i, cv2.CC_STAT_WIDTH]
        h = stats[i, cv2.CC_STAT_HEIGHT]
        area = stats[i, cv2.CC_STAT_AREA]
        (cX, cY) = centroids[i]

        # TODO: change these area thresholds
        img_area = img.shape[0] * img.shape[1]
        if area > min_area * img_area and area < max_area * img_area:
            # the bbox should be a vertical rectangle
            if w <= h or abs(w-h) < 10:
                componentMask = (labels == i).astype("uint8") * 255
                digits_imgs.append(componentMask[y:y + h, x:x + w])
                digits_x.append(x)
    
    # sort the digits based on x
    indices = np.argsort(digits_x).tolist()

    sorted_digit_imgs = []
    for i in indices:
        sorted_digit_imgs.append(digits_imgs[i])

    resized_imgs = []
    for i in range(len(sorted_digit_imgs)):
        # resize to 26x26
        resized_img = cv2.resize(sorted_digit_imgs[i], (26, 26), interpolation=cv2.INTER_AREA)
        # add a 2 pixel padding
        resized_img = np.pad(resized_img, (2,2), 'constant', constant_values=0)
        resized_imgs.append(resized_img)

        # from 0-255 to 0-1
        resized_imgs[i] = resized_imgs[i].astype(float) / 255
    
    if debug:
        show_resized_images(resized_imgs, cropped_license_image)
    
    print(f"{len(resized_imgs)}/8 digits detected")

    return resized_imgs, cropped_license_image


def read_plate(image_name, char_model_path=DEFAULT_CHAR_MODEL_PATH,
                plate_model_path=DEFAULT_PLATE_MODEL_PATH, lane_region=None, report_rejected=False):
    """Full pipeline (vehicle -> plate -> characters), with a hard pass/fail
    gate instead of a printed warning - this is what a production worker
    should call, not detect_and_crop_plate()/the char model directly.

    A read is only "success": True if the character detector found
    EXACTLY PLATE_LENGTH characters with the letter in LETTER_POSITION
    and digits everywhere else. Anything short of that (wrong character
    count, letter/digit in the wrong slot) comes back as "success": False
    with a human-readable "reason" - a caller filling in a form
    automatically needs to know whether to trust a result, not just see
    a warning printed to a log it isn't reading.

    Returns a dict:
        success: bool
        plate_text: str or None - space-joined characters, left to right
                    (only set when success is True)
        characters: list of (character, confidence) tuples, left to right,
                    whatever was detected - returned even on failure, for
                    debugging/audit
        character_boxes: one [xmin, ymin, xmax, ymax] per entry of
                         `characters`, same order, within plate_crop
        reason: str or None - why success is False
        plate_crop: the cropped plate image (RGB numpy array)
        vehicle_crop: the cropped vehicle image (RGB numpy array)
        vehicle_box: (xmin, ymin, xmax, ymax) of the vehicle in the
                     ORIGINAL (uncropped) image
        plate_box: (xmin, ymin, xmax, ymax) of the plate, also in the
                   ORIGINAL image's coordinate space - both boxes can be
                   drawn directly on the same full frame
    """
    candidates = []
    detect_and_crop_plate(
        image_name, plate_model_path=plate_model_path,
        return_vehicle_crop=True, return_boxes=True, lane_region=lane_region,
        report_rejected=report_rejected, candidates_out=candidates)

    char_model = _get_char_detector(char_model_path)
    best_failure = None
    for plate_crop, vehicle_crop, vehicle_box, plate_box in candidates:
        result = _read_characters(char_model, plate_crop, vehicle_crop, vehicle_box, plate_box)
        if result["success"]:
            return result
        # no candidate read: report the one that looks most like a plate
        # (closest to 8 characters, then the most confident)
        score = (-abs(len(result["characters"]) - PLATE_LENGTH), sum(c for _n, c in result["characters"]))
        if best_failure is None or score > best_failure[0]:
            best_failure = (score, result)
    return best_failure[1]


def _read_characters(char_model, plate_crop, vehicle_crop, vehicle_box, plate_box):
    """Runs the character detector on one plate crop and applies the format
    check - see read_plate() for the result's shape."""
    # agnostic_nms: two overlapping boxes of DIFFERENT classes on the same
    # glyph (a "7" also read as "1" and the like) are merged into the more
    # confident one. By default NMS runs per class, so such a double read
    # survived and made a clean plate fail the exact-8-characters check.
    results = char_model(plate_crop, verbose=False, agnostic_nms=True)[0]

    detections = []
    for box in results.boxes:
        x_center = box.xywh[0][0].item()
        class_name = results.names[int(box.cls[0])]
        confidence = box.conf[0].item()
        xyxy = [round(float(v), 1) for v in box.xyxy[0].tolist()]
        detections.append((x_center, class_name, confidence, xyxy))
    detections.sort(key=lambda d: d[0])  # left to right

    characters = [(name, confidence) for _, name, confidence, _box in detections]
    # Same order as `characters`, each (xmin, ymin, xmax, ymax) within
    # plate_crop - persisted alongside every read (good or bad) so a
    # read can later become a character-detector training example once
    # its true text is known (see worker/export_ocr_mismatches.py).
    character_boxes = [xyxy for _, _name, _confidence, xyxy in detections]

    def failure(reason):
        return {
            "success": False,
            "plate_text": None,
            "characters": characters,
            "character_boxes": character_boxes,
            "reason": reason,
            "plate_crop": plate_crop,
            "vehicle_crop": vehicle_crop,
            "vehicle_box": vehicle_box,
            "plate_box": plate_box,
        }

    if len(characters) != PLATE_LENGTH:
        return failure(f"expected {PLATE_LENGTH} characters, got {len(characters)}")

    letter = characters[LETTER_POSITION][0]
    if letter.isdigit():
        return failure(f"position {LETTER_POSITION} should be a letter, got digit {letter!r}")

    for i, (char, _confidence) in enumerate(characters):
        if i != LETTER_POSITION and not char.isdigit():
            return failure(f"position {i} should be a digit, got letter {char!r}")

    return {
        "success": True,
        "plate_text": " ".join(char for char, _confidence in characters),
        "characters": characters,
        "character_boxes": character_boxes,
        "reason": None,
        "plate_crop": plate_crop,
        "vehicle_crop": vehicle_crop,
        "vehicle_box": vehicle_box,
        "plate_box": plate_box,
    }

