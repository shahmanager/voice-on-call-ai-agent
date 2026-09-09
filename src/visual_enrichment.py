"""OCR and optional structured vision enrichment with fail-closed review rules."""
from __future__ import annotations

import base64
import http.client
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from mimetypes import guess_type
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from knowledge_models import VisualRecord


class EnrichmentError(ValueError):
    pass


@dataclass
class OcrBox:
    text: str
    box: list[float]
    confidence: float
    label: str = "text"
    order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "box": self.box, "confidence": self.confidence,
                "label": self.label, "order": self.order}


GEMINI_VISUAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "imageType": {"type": "string", "enum": ["printer_ui", "procedure", "wiring", "parts", "table", "photo", "decorative", "unknown"]},
        "screenName": {"type": "string"},
        "summary": {"type": "string"},
        "visibleText": {"type": "array", "items": {"type": "string"}},
        "regions": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"name": {"type": "string"}, "location": {"type": "string"}, "purpose": {"type": "string"}},
            "required": ["name", "location", "purpose"]}},
        "statusFields": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"label": {"type": "string"}, "value": {"type": "string"}, "location": {"type": "string"}},
            "required": ["label", "value", "location"]}},
        "components": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"name": {"type": "string"}, "location": {"type": "string"}, "description": {"type": "string"}},
            "required": ["name", "location", "description"]}},
        "controls": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"label": {"type": "string"}, "location": {"type": "string"}, "action": {"type": "string"}},
            "required": ["label", "location", "action"]}},
        "arrows": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"from": {"type": "string"}, "to": {"type": "string"}, "meaning": {"type": "string"}},
            "required": ["from", "to", "meaning"]}},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "unresolved": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reviewRequired": {"type": "boolean"},
    },
    "required": ["imageType", "screenName", "summary", "visibleText", "regions", "statusFields",
                 "components", "controls", "arrows", "warnings", "unresolved", "confidence", "reviewRequired"],
}


def normalize_paddleocr_vl(result: Any) -> list[OcrBox]:
    """Keep PaddleOCR-VL's reading order and layout labels, not just OCR text."""
    data = result.json if hasattr(result, "json") else result
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        return []
    data = data.get("res", data)
    blocks = data.get("parsing_res_list", []) if isinstance(data, dict) else []
    boxes: list[OcrBox] = []
    for fallback_order, block in enumerate(blocks):
        if not isinstance(block, dict):
            continue
        text = str(block.get("block_content", "")).strip()
        bbox = block.get("block_bbox", [])
        if not text or not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            continue
        boxes.append(OcrBox(text=text, box=[float(v) for v in bbox], confidence=0.0,
                            label=str(block.get("block_label", "text")),
                            order=int(block.get("block_order", fallback_order))))
    return sorted(boxes, key=lambda box: box.order)


@runtime_checkable
class OcrProvider(Protocol):
    name: str
    version: str

    def extract(self, image_path: Path) -> list[OcrBox]: ...


class PaddleOcrProvider:
    name = "paddleocr"

    def __init__(self, *, lang: str = "en") -> None:
        self.lang = lang
        self._engine = None
        # PaddleOCR 3.7 + the cached PP-OCRv6 CPU models can hit an unsupported oneDNN
        # attribute on some Windows/Paddle builds. Disable that optional accelerator before
        # importing Paddle so OCR remains available through the portable CPU executor.
        os.environ.setdefault("FLAGS_use_mkldnn", "0")
        try:
            import paddleocr  # type: ignore
            try:
                import paddle  # type: ignore
                paddle.set_flags({"FLAGS_use_mkldnn": False})
            except Exception:
                pass
            self.version = getattr(paddleocr, "__version__", "unknown")
        except ImportError as exc:
            raise EnrichmentError("PaddleOCR is not installed in the active environment") from exc

    def extract(self, image_path: Path) -> list[OcrBox]:
        try:
            from paddleocr import PaddleOCR  # type: ignore
            if self._engine is None:
                self._engine = PaddleOCR(lang=self.lang, use_doc_orientation_classify=False,
                                         use_doc_unwarping=False, use_textline_orientation=False,
                                         device="cpu", enable_mkldnn=False, enable_hpi=False)
            result = self._engine.predict(str(image_path))
            boxes: list[OcrBox] = []
            for page in result:
                data = page.json if hasattr(page, "json") else page
                if isinstance(data, str):
                    data = json.loads(data)
                data = data.get("res", data) if isinstance(data, dict) else {}
                texts = data.get("rec_texts", [])
                scores = data.get("rec_scores", [])
                polys = data.get("rec_polys", data.get("dt_polys", []))
                for text, score, box in zip(texts, scores, polys):
                    boxes.append(OcrBox(str(text), [float(v) for point in box for v in point], float(score)))
            return boxes
        except Exception as exc:
            raise EnrichmentError(f"PaddleOCR failed for {image_path.name}: {exc}") from exc


class PaddleOcrVlProvider:
    """Structured page parser. Intended for rendered manual pages, not cropped assets."""
    name = "paddleocr-vl"

    def __init__(self, *, device: str | None = None) -> None:
        self.device = device or os.getenv("ONCALL_PADDLE_DEVICE", "cpu")
        self._engine = None
        try:
            import paddleocr  # type: ignore
            self.version = getattr(paddleocr, "__version__", "unknown")
        except ImportError as exc:
            raise EnrichmentError("PaddleOCR-VL is not installed in the active environment") from exc

    def extract(self, image_path: Path) -> list[OcrBox]:
        try:
            from paddleocr import PaddleOCRVL  # type: ignore
            if self._engine is None:
                self._engine = PaddleOCRVL(pipeline_version="v1.6", device=self.device,
                                           use_ocr_for_image_block=True, format_block_content=True)
            boxes: list[OcrBox] = []
            for result in self._engine.predict_iter(str(image_path)):
                boxes.extend(normalize_paddleocr_vl(result))
            return boxes
        except Exception as exc:
            raise EnrichmentError(f"PaddleOCR-VL failed for {image_path.name}: {exc}") from exc


@runtime_checkable
class VisionProvider(Protocol):
    name: str
    version: str

    def enrich(self, image_path: Path, *, ocr_boxes: list[OcrBox], nearby_text: list[str],
               metadata: dict[str, Any]) -> dict[str, Any]: ...


class OpenAICompatibleVisionProvider:
    name = "openai-compatible-vision"
    version = "1"

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None, timeout: float = 30.0) -> None:
        self.base_url = (base_url or os.getenv("ONCALL_VISION_BASE_URL", "")).rstrip("/")
        self.api_key = api_key or os.getenv("ONCALL_VISION_API_KEY", "") or os.getenv("GEMINI_API_KEY", "")
        self.model = model or os.getenv("ONCALL_VISION_MODEL", "")
        self.timeout = timeout

    def enrich(self, image_path: Path, *, ocr_boxes: list[OcrBox], nearby_text: list[str],
               metadata: dict[str, Any]) -> dict[str, Any]:
        if not self.base_url or not self.model or not self.api_key:
            raise EnrichmentError("vision provider is not configured")
        encoded = base64.b64encode(Path(image_path).read_bytes()).decode()
        prompt = {"metadata": metadata, "nearby_text": nearby_text,
                  "ocr_boxes": [box.to_dict() for box in ocr_boxes],
                  "rules": ["Return JSON only.", "Never infer hidden behavior.",
                            "Only report labels, values, warnings, regions, controls, arrows, and parts visible in the image or nearby text."]}
        payload = {"model": self.model, "temperature": 0,
                   "response_format": {"type": "json_object"},
                   "messages": [{"role": "user", "content": [
                       {"type": "text", "text": json.dumps(prompt)},
                       {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
                   ]}]}
        request = urllib.request.Request(self.base_url + "/chat/completions",
                                         data=json.dumps(payload).encode(), method="POST",
                                         headers={"Authorization": "Bearer " + self.api_key,
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode())
            content = body["choices"][0]["message"]["content"]
            return json.loads(content)
        except (urllib.error.URLError, TimeoutError) as exc:
            raise EnrichmentError(f"vision request failed: {exc}") from exc
        except (KeyError, json.JSONDecodeError) as exc:
            raise EnrichmentError("vision response was not valid structured JSON") from exc


class GeminiStructuredVisionProvider:
    """Native Gemini structured vision, with a closed schema and no SDK dependency."""
    name = "gemini-structured-vision"

    def __init__(self, *, api_key: str | None = None, model: str | None = None,
                 timeout: float = 60.0) -> None:
        self.api_key = api_key or os.getenv("GEMINI_API_KEY", "") or os.getenv("GOOGLE_API_KEY", "")
        configured = model or os.getenv("ONCALL_VISION_MODELS") or os.getenv("ONCALL_VISION_MODEL")
        self.models = [x.strip() for x in configured.split(",") if x.strip()] if configured else [
            "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash"]
        self.version = ",".join(self.models)
        self.timeout = timeout

    def enrich(self, image_path: Path, *, ocr_boxes: list[OcrBox], nearby_text: list[str],
               metadata: dict[str, Any]) -> dict[str, Any]:
        if not self.api_key:
            raise EnrichmentError("GEMINI_API_KEY or GOOGLE_API_KEY is required")
        prompt = {
            "task": "Describe this complete manual page for grounded printer support.",
            "rules": [
                "Use only visible page evidence and supplied extracted context.",
                "Preserve control labels, values, spatial relationships, arrows, and step order exactly.",
                "Do not infer a control action unless the page states it; put ambiguity in unresolved.",
                "Treat OCR as a hint and resolve it against the image.",
            ],
            "metadata": metadata,
            "nearbyText": nearby_text,
            "pageLayout": [box.to_dict() for box in ocr_boxes],
        }
        mime = guess_type(str(image_path))[0] or "image/png"
        payload = {
            "contents": [{"role": "user", "parts": [
                {"text": json.dumps(prompt, ensure_ascii=False)},
                {"inlineData": {"mimeType": mime, "data": base64.b64encode(image_path.read_bytes()).decode()}},
            ]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                                 "responseJsonSchema": GEMINI_VISUAL_SCHEMA},
        }
        errors = []
        for model in self.models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                             headers={"Content-Type": "application/json",
                                                      "x-goog-api-key": self.api_key})
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    body = json.loads(response.read().decode())
                content = body["candidates"][0]["content"]["parts"][0]["text"]
                result = validate_visual_payload(json.loads(content), ocr_boxes=ocr_boxes, nearby_text=nearby_text)
                self.version = model
                return result
            except (urllib.error.URLError, TimeoutError, http.client.RemoteDisconnected,
                    KeyError, IndexError, json.JSONDecodeError, EnrichmentError) as exc:
                errors.append(f"{model}: {getattr(exc, 'code', type(exc).__name__)}")
        raise EnrichmentError("Gemini vision failed; " + "; ".join(errors))


def validate_visual_payload(payload: dict[str, Any], *, ocr_boxes: list[OcrBox], nearby_text: list[str]) -> dict[str, Any]:
    allowed = {"imageType", "screenName", "summary", "visibleText", "regions", "statusFields",
               "components", "controls", "arrows", "warnings", "unresolved", "confidence", "reviewRequired"}
    unknown = set(payload) - allowed
    if unknown:
        raise EnrichmentError(f"vision payload has unknown fields: {sorted(unknown)}")
    out = dict(payload)
    out["visibleText"] = [str(x) for x in out.get("visibleText", [])]
    out["warnings"] = [str(x) for x in out.get("warnings", [])]
    out["unresolved"] = [str(x) for x in out.get("unresolved", [])]
    out["confidence"] = max(0.0, min(1.0, float(out.get("confidence", 0.0))))
    ocr_text = {box.text.strip().lower() for box in ocr_boxes if box.text.strip()}
    for label in out["visibleText"]:
        if label.strip().lower() not in ocr_text and out["confidence"] < 0.9:
            out["unresolved"].append(f"unconfirmed label: {label}")
    if out["warnings"] or any(ch.isdigit() for x in out["visibleText"] for ch in x):
        out["reviewRequired"] = True
    if out["confidence"] < 0.8 or out["unresolved"]:
        out["reviewRequired"] = True
    return out


def build_visual_record(*, image_id: str, document_id: str, image_path: Path,
                        section: str, page: str, ordinal: int, nearby_text: list[str],
                        ocr_boxes: list[OcrBox], vision: dict[str, Any] | None = None,
                        provider: str = "", provider_version: str = "") -> VisualRecord:
    vision = validate_visual_payload(vision or {"imageType": "unknown", "confidence": 0},
                                     ocr_boxes=ocr_boxes, nearby_text=nearby_text)
    image_type = str(vision.get("imageType", "unknown"))
    # Machine confidence never substitutes for the human gold-set/release gate.
    review = "pending"
    return VisualRecord(
        image_id=image_id, document_id=document_id, image_type=image_type,
        section=section, page=page, ordinal=ordinal, original_path=str(image_path),
        nearby_text=nearby_text, ocr_text=" ".join(box.text for box in ocr_boxes),
        screen_name=str(vision.get("screenName", "")), summary=str(vision.get("summary", "")),
        visible_text=vision.get("visibleText", []),
        ocr_boxes=[box.to_dict() for box in ocr_boxes],
        screen_regions=vision.get("regions", []), status_fields=vision.get("statusFields", []),
        components=vision.get("components", []),
        controls=vision.get("controls", []), arrows=vision.get("arrows", []),
        warnings=vision.get("warnings", []), unresolved=vision.get("unresolved", []),
        provider=provider, provider_version=provider_version,
        confidence=float(vision.get("confidence", 0)), review_status=review,
    )
