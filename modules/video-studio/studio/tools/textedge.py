"""Find large text cut by the frame edge (PP-OCRv3 DB detector from OpenCV Zoo).

usage: textedge.py frame.png [...]  ->  JSON list: per frame, large text boxes touching left/right/top/bottom edge.
Coordinates are normalised to a 1080-px-wide frame. "Large" = box height >= MIN_H (captions, titles), so small
UI text on laptop screens in the background is ignored.
"""
import json
import sys

import cv2
import numpy as np

MODEL = "/opt/vektor/video-vision/models/zoo/text_detection_ppocr/text_detection_en_ppocrv3_2023may.onnx"
MIN_H = 30
EDGE = 6


def main(paths: list[str]) -> list[dict]:
    det = cv2.dnn_TextDetectionModel_DB(MODEL)
    det.setBinaryThreshold(0.3).setPolygonThreshold(0.5).setMaxCandidates(200).setUnclipRatio(2.0)
    det.setInputParams(1.0 / 255.0, (736, 1312), (122.67891434, 116.66876762, 104.00698793), True)
    out = []
    for p in paths:
        img = cv2.imread(p)
        if img is None:
            out.append({"frame": p, "error": "unreadable"})
            continue
        scale = 1080.0 / img.shape[1]
        img = cv2.resize(img, (1080, int(round(img.shape[0] * scale))), interpolation=cv2.INTER_AREA)
        h, w = img.shape[:2]
        polys, _ = det.detect(img)
        cut = []
        for poly in polys:
            pts = np.array(poly).reshape(-1, 2)
            x0, y0 = pts.min(axis=0)
            x1, y1 = pts.max(axis=0)
            bh = y1 - y0
            if bh < MIN_H:
                continue
            sides = [s for s, hit in (("left", x0 <= EDGE), ("right", x1 >= w - EDGE),
                                      ("top", y0 <= EDGE), ("bottom", y1 >= h - EDGE)) if hit]
            if sides:
                cut.append({"box": [int(x0), int(y0), int(x1), int(y1)], "height": int(bh), "edges": sides})
        out.append({"frame": p.rsplit("/", 1)[-1], "size": [w, h], "large_text_at_edge": cut})
    return out


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:]), ensure_ascii=False))
