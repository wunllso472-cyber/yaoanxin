"""端侧文字行检测：板上 NPU 跑 PP-OCR（/root/models/pp_ocr.mud），实测 1280×960 药盒照片 0.17 秒。

只用它的"行框"给关键字段定位（再裁图交给云端 OCR-Jev 打分）；它自己的识别结果不可靠
（实测把药盒上的"国药准字"批准文号读错了好几个字），读字交给云端 MiniCPM-OCR。
"""
import logging
import tempfile

log = logging.getLogger('yaoanxin.npu_ocr')
MODEL = '/root/models/pp_ocr.mud'
_ocr = None


def detect_lines(jpeg):
    """返回 [(文字, (x1, y1, x2, y2))]，坐标是原图像素。失败返回 []（调用方会退回 MiniCPM-V 定位）。"""
    global _ocr
    try:
        from maix import image, nn
        if _ocr is None:
            _ocr = nn.PP_OCR(model=MODEL)
        with tempfile.NamedTemporaryFile(suffix='.jpg', dir='/tmp') as f:
            f.write(jpeg)
            f.flush()
            img = image.load(f.name, format=image.Format.FMT_BGR888)       # PP-OCR 要 BGR888
        W, H = img.width(), img.height()
        iw, ih = _ocr.input_width(), _ocr.input_height()
        scale = min(iw / W, ih / H)
        ox, oy = (iw - W * scale) / 2, (ih - H * scale) / 2                # FIT_CONTAIN 的留边
        objs = _ocr.detect(img.resize(iw, ih, image.Fit.FIT_CONTAIN))
        out = []
        for i in range(len(objs)):
            o = objs[i]
            pts = o.box.to_list()
            xs, ys = pts[0::2], pts[1::2]
            box = ((min(xs) - ox) / scale, (min(ys) - oy) / scale, (max(xs) - ox) / scale, (max(ys) - oy) / scale)
            out.append((o.char_str(), box))
        return out
    except Exception as e:  # noqa: BLE001
        log.warning('端侧 PP-OCR 失败，改用 MiniCPM-V 定位: %s', e)
        return []
