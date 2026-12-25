"""把本轮提示词、截图和已提取的视频帧组装成百炼兼容的消息。"""

from base64 import b64encode
from dataclasses import dataclass, field
from typing import Any, Literal

from pickpilot.core.exceptions import ModelError

_SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}


@dataclass(frozen=True, slots=True)
class ImageInput:
    """调用方提供的单张图片。只接收内存中的字节，不读取路径或远程地址。"""

    # 截图可能含个人信息，调试时打印对象不能带出原始图片。
    data: bytes = field(repr=False)
    mime_type: Literal["image/png", "image/jpeg"]


def _check_image(image: ImageInput, max_image_bytes: int) -> None:
    if not isinstance(image, ImageInput) or not isinstance(image.data, bytes):
        raise ModelError("请使用 ImageInput 传入图片字节")
    if len(image.data) > max_image_bytes:
        raise ModelError("单张图片超出大小上限，请压缩后重试")
    if not isinstance(image.mime_type, str) or image.mime_type not in _SIGNATURES:
        raise ModelError("模型图片仅支持 PNG 和 JPEG 格式")

    # 文件头检查用于拦截类型误标和空内容，不解码图片，也不保证像素数据完整。
    signature = _SIGNATURES[image.mime_type]
    if len(image.data) <= len(signature) or not image.data.startswith(signature):
        raise ModelError("图片内容缺失或文件头与声明的格式不符")


def validate_images(
    images: tuple[ImageInput, ...],
    *,
    max_images: int,
    max_image_bytes: int,
    max_total_bytes: int,
) -> None:
    """预览和发送共用同一组检查。这里只读文件头和字节数，无需提前编码图片。"""
    # 拒绝布尔值或小数充当上限，图片集合也须固定，避免校验后顺序或数量变动。
    limits = (max_images, max_image_bytes, max_total_bytes)
    if any(type(limit) is not int or limit <= 0 for limit in limits):
        raise ModelError("图片数量、单图和总字节上限须为正整数")
    if not isinstance(images, tuple):
        raise ModelError("请按顺序用元组传入图片")
    if len(images) > max_images:
        raise ModelError("图片数量超出上限，请减少截图或视频帧")

    # 先按原始字节数检查整组图片，避免末尾一帧无效时仍编码前面的大图。
    total_bytes = 0
    for image in images:
        _check_image(image, max_image_bytes)
        total_bytes += len(image.data)
        if total_bytes > max_total_bytes:
            raise ModelError("图片总大小超出上限，请压缩或减少图片")


def build_messages(
    prompt: str,
    system: str | None,
    images: tuple[ImageInput, ...],
    *,
    max_images: int,
    max_image_bytes: int,
    max_total_bytes: int,
) -> list[dict[str, Any]]:
    """组装一次单轮请求。返回值包含原文和图片数据，只供模型调用使用。"""
    for message in (prompt,) if system is None else (system, prompt):
        if not isinstance(message, str) or not message.strip():
            raise ModelError("模型消息须为非空文本")

    validate_images(
        images,
        max_images=max_images,
        max_image_bytes=max_image_bytes,
        max_total_bytes=max_total_bytes,
    )
    messages: list[dict[str, Any]] = []
    if system is not None:
        messages.append({"role": "system", "content": system})
    messages.append(user_message(prompt, images))
    return messages


def user_message(prompt: str, images: tuple[ImageInput, ...]) -> dict[str, Any]:
    """单轮和多轮共用图片编码。调用方先按整次请求校验附件数量、类型与大小。"""
    if not images:
        return {"role": "user", "content": prompt}

    # 帧序是证据的一部分。每张图片占一个块，最后放本轮问题。
    blocks: list[dict[str, Any]] = []
    for image in images:
        encoded = b64encode(image.data).decode("ascii")
        url = f"data:{image.mime_type};base64,{encoded}"
        blocks.append({"type": "image_url", "image_url": {"url": url}})
    blocks.append({"type": "text", "text": prompt})
    return {"role": "user", "content": blocks}
