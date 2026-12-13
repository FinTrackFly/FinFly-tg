import asyncio
from io import BytesIO

from langchain_core.messages import HumanMessage
from PIL import Image, ImageOps

from finfly.services.agents.llm import ask, llm, upload_image
from finfly.services.agents.prompts import OCR_PROMPT
from finfly.services.agents.schemas import ReceiptState

FOCUS = {
    "date": "Перепиши только строки с датой и временем операции.",
    "total": "Перепиши только строки с итогом к оплате и валютой.",
}


def preprocess(data: bytes) -> bytes:
    with Image.open(BytesIO(data)) as image:
        cleaned = ImageOps.autocontrast(
            ImageOps.grayscale(ImageOps.exif_transpose(image))
        )
        output = BytesIO()
        cleaned.save(output, format="JPEG")
        return output.getvalue()


async def ocr_agent(state: ReceiptState) -> ReceiptState:
    action = state.get("action")
    image = state["image"]
    if action == "preprocess":
        image = await asyncio.to_thread(preprocess, image)
    file_id = await upload_image(image)
    prompt = FOCUS.get(action, OCR_PROMPT)
    response = await ask(
        llm,
        [
            HumanMessage(
                content=[
                    {"type": "text", "text": prompt},
                    {"type": "image", "file_id": file_id},
                ]
            )
        ],
    )
    scanned = response.text.strip()
    if action in FOCUS:
        return {"focused_text": scanned}
    return {
        "raw_text": scanned or state.get("raw_text", ""),
        "focused_text": "",
    }
