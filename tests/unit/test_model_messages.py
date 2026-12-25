"""只使用合成的文件头和载荷，离线检查消息结构及校验边界。"""

from dataclasses import FrozenInstanceError
from unittest.mock import patch

import pytest

from pickpilot.core.exceptions import ModelError
from pickpilot.core.llm.messages import ImageInput, build_messages

SCREENSHOT = ImageInput(b"\x89PNG\r\n\x1a\nscreenshot", "image/png")
FRAME = ImageInput(b"\xff\xd8\xffframe", "image/jpeg")


def test_plain_text_keeps_original_content() -> None:
    prompt = "  比较配置\n"
    assert build_messages(prompt, None, (), max_images=1, max_image_bytes=1, max_total_bytes=1) == [
        {"role": "user", "content": prompt}
    ]


def test_image_blocks_keep_order_and_end_with_prompt() -> None:
    # 数量、单图和总字节数都刚好达到上限。Base64 膨胀不计入原图大小。
    messages = build_messages(
        "找出差异",
        "按证据回答",
        (SCREENSHOT, FRAME),
        max_images=2,
        max_image_bytes=len(SCREENSHOT.data),
        max_total_bytes=len(SCREENSHOT.data) + len(FRAME.data),
    )
    assert messages[0] == {"role": "system", "content": "按证据回答"}
    assert messages[1]["role"] == "user"
    assert messages[1]["content"] == [
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,iVBORw0KGgpzY3JlZW5zaG90"},
        },
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/ZnJhbWU="}},
        {"type": "text", "text": "找出差异"},
    ]


def test_image_is_frozen_and_repr_hides_bytes() -> None:
    assert "screenshot" not in repr(SCREENSHOT)
    with pytest.raises(FrozenInstanceError):
        SCREENSHOT.data = b"changed"


@pytest.mark.parametrize("prompt, system", [(" \n", None), (None, None), ("提问", ""), ("提问", 1)])
def test_image_does_not_replace_required_text(prompt, system) -> None:
    with pytest.raises(ModelError, match="非空文本"):
        build_messages(
            prompt, system, (FRAME,), max_images=1, max_image_bytes=64, max_total_bytes=64
        )


@pytest.mark.parametrize(
    "images",
    [
        [FRAME],
        ("https://example.invalid/private",),
        (ImageInput("private.png", "image/png"),),
        (ImageInput(bytearray(SCREENSHOT.data), "image/png"),),
        (ImageInput(b"", "image/png"),),
        (ImageInput(b"\xff\xd8\xff", "image/jpeg"),),
        (ImageInput(b"private", "image/png"),),
        (ImageInput(SCREENSHOT.data, "image/jpeg"),),
        (ImageInput(FRAME.data, "image/png"),),
        (ImageInput(FRAME.data, "image/private"),),
    ],
)
def test_invalid_images_are_rejected_without_disclosing_inputs(images) -> None:
    with pytest.raises(ModelError) as error:
        build_messages(
            "private", None, images, max_images=1, max_image_bytes=64, max_total_bytes=64
        )
    assert "private" not in str(error.value)
    assert "screenshot" not in str(error.value)


@pytest.mark.parametrize(
    "count, size, total, reason",
    [
        (1, len(SCREENSHOT.data), 64, "数量超出"),
        (2, len(SCREENSHOT.data) - 1, 64, "大小上限"),
        (2, 64, len(SCREENSHOT.data) + len(FRAME.data) - 1, "总大小超出"),
        (0, 1, 64, "正整数"),
        (2, -1, 64, "正整数"),
        (True, 64, 64, "正整数"),
        (2, 64.5, 64, "正整数"),
        (2, 64, False, "正整数"),
    ],
)
def test_invalid_limits_and_excess_images(count, size, total, reason) -> None:
    # 第二张更大，确保逐张检查，不会只看第一张或静默丢掉超限的证据。
    with (
        patch("pickpilot.core.llm.messages.b64encode") as encode,
        pytest.raises(ModelError, match=reason),
    ):
        build_messages(
            "比较价格",
            None,
            (FRAME, SCREENSHOT),
            max_images=count,
            max_image_bytes=size,
            max_total_bytes=total,
        )
    encode.assert_not_called()
