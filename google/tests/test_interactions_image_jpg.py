"""A photo labelled image/jpg reaches Gemini 3 and later."""
import base64

from conftest import load_plugin_module


def test_a_photo_labelled_image_jpg_is_sent_as_image_jpeg():
    """API clients often label a JPEG ``image/jpg``. Interactions only lists ``image/jpeg``, so the photo has to
    go out under that name, in a user message and in a tool result alike, instead of being left out."""
    interactions = load_plugin_module("interactions")
    jpg_b64 = base64.b64encode(b"\xff\xd8\xff\xe0 jpeg").decode("ascii")
    photo = {"type": "image_url", "image_url": {"url": f"data:image/jpg;base64,{jpg_b64}"}}

    steps, _ = interactions.build_input_steps([
        {"role": "user", "content": [{"type": "text", "text": "What is this?"}, photo]},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "camera", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "snapshot"}, photo]},
    ])

    image = {"type": "image", "mime_type": "image/jpeg", "data": jpg_b64}
    sent = {step["type"]: step for step in steps}
    assert sent["user_input"]["content"] == [{"type": "text", "text": "What is this?"}, image]
    assert sent["function_result"]["result"] == [{"type": "text", "text": "snapshot"}, image]
