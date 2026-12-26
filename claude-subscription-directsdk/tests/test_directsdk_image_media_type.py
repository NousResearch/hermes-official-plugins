"""Regressions (#1020): sniff base64 image media types and replace unsendable images with placeholders.

A tool result or replayed history carrying e.g. JPEG bytes labeled ``image/png`` (or an
unsupported format / invalid base64) otherwise triggers an Anthropic HTTP 400 on every later turn.
"""
from __future__ import annotations

import base64

import pytest

import directsdk as native
from directsdk import content_blocks

JPEG_BYTES = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
PNG_BYTES = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
GIF87A_BYTES = b'GIF87a\x01\x00\x01\x00\x80\x00\x00'
GIF89A_BYTES = b'GIF89a\x01\x00\x01\x00\x80\x00\x00'
WEBP_BYTES = b'RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00'
BMP_BYTES = b'BM\x1e\x00\x00\x00\x00\x00\x00\x00\x1a\x00\x00\x00'
TIFF_LE_BYTES = b'II*\x00\x08\x00\x00\x00'
TIFF_BE_BYTES = b'MM\x00*\x00\x00\x00\x08'
ICO_BYTES = b'\x00\x00\x01\x00\x01\x00\x10\x10'
HEIC_BYTES = b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic'
AVIF_COMPAT_BYTES = b'\x00\x00\x00\x1cftypmif1\x00\x00\x00\x00mif1avif'
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
SVG_BOM_BYTES = b'\xef\xbb\xbf<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>'


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode('ascii')


def _tool_history(url: str) -> list[dict]:
    return [
        {'role': 'user', 'content': 'capture the page'},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'call_1', 'type': 'function', 'function': {'name': 'browser_exec', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': [
            {'type': 'text', 'text': 'screenshot:'},
            {'type': 'image_url', 'image_url': {'url': url}},
        ]},
        {'role': 'assistant', 'content': 'I see it.'},
        {'role': 'user', 'content': 'what is in the top-left corner?'},
    ]


def test_mislabeled_jpeg_in_tool_result_is_corrected_to_image_jpeg():
    jpeg_b64 = _b64(JPEG_BYTES)
    _, frames = native.prepare_history(_tool_history(f'data:image/png;base64,{jpeg_b64}'))
    tool_result = frames[2]['message']['content'][0]
    assert tool_result['type'] == 'tool_result'
    assert tool_result['content'][1] == {
        'type': 'image',
        'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': jpeg_b64},
    }


@pytest.mark.parametrize(
    ('declared', 'raw', 'expected'),
    [
        ('image/png', JPEG_BYTES, 'image/jpeg'),
        ('image/jpeg', PNG_BYTES, 'image/png'),
        ('image/png', GIF87A_BYTES, 'image/gif'),
        ('image/png', GIF89A_BYTES, 'image/gif'),
        ('image/png', WEBP_BYTES, 'image/webp'),
        ('application/octet-stream', JPEG_BYTES, 'image/jpeg'),
        ('', PNG_BYTES, 'image/png'),
        ('image/png;charset=utf-8', JPEG_BYTES, 'image/jpeg'),
        ('IMAGE/PNG', JPEG_BYTES + b'\x00' * 4096, 'image/jpeg'),
    ],
)
def test_sniffed_supported_formats_override_wrong_declared_media_type(declared, raw, expected):
    payload = _b64(raw)
    out = content_blocks([{'type': 'image_url', 'image_url': {'url': f'data:{declared};base64,{payload}'}}])
    assert out == [{'type': 'image', 'source': {'type': 'base64', 'media_type': expected, 'data': payload}}]


def test_multiline_large_base64_still_sniffs_media_type():
    raw = JPEG_BYTES + b'\xab' * 3000
    b64 = _b64(raw)
    wrapped = '\n'.join(b64[i:i + 76] for i in range(0, len(b64), 76))
    out = content_blocks([{'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{wrapped}'}}])
    assert out == [{'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': wrapped}}]


def test_image_jpg_alias_normalized_to_image_jpeg():
    out = content_blocks([{'type': 'image_url', 'image_url': {'url': 'data:image/jpg;base64,AA=='}}])
    assert out == [{'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': 'AA=='}}]


@pytest.mark.parametrize(
    ('raw', 'expected_label'),
    [
        (BMP_BYTES, 'image/bmp'),
        (TIFF_LE_BYTES, 'image/tiff'),
        (TIFF_BE_BYTES, 'image/tiff'),
        (ICO_BYTES, 'image/x-icon'),
        (HEIC_BYTES, 'image/heic'),
        (AVIF_COMPAT_BYTES, 'image/avif'),
        (SVG_BYTES, 'image/svg+xml'),
        (SVG_BOM_BYTES, 'image/svg+xml'),
    ],
)
def test_unsupported_magic_bytes_become_text_placeholder_even_when_labeled_png(raw, expected_label):
    out = content_blocks([{'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{_b64(raw)}'}}])
    assert len(out) == 1
    assert out[0]['type'] == 'text'
    assert expected_label in out[0]['text']


@pytest.mark.parametrize(
    ('declared', 'expected_label'),
    [
        ('image/svg+xml', 'image/svg+xml'),
        ('image/bmp', 'image/bmp'),
        ('application/octet-stream', 'application/octet-stream'),
        ('', 'unknown'),
    ],
)
def test_unsupported_declared_media_type_with_unknown_bytes_becomes_text_placeholder(declared, expected_label):
    out = content_blocks([{'type': 'image_url', 'image_url': {'url': f'data:{declared};base64,AA=='}}])
    assert len(out) == 1
    assert out[0]['type'] == 'text'
    assert expected_label in out[0]['text']


@pytest.mark.parametrize('bad_b64', ['', '   ', '!!!not-base64!!!', 'ABC'])
def test_empty_or_invalid_base64_becomes_text_placeholder(bad_b64):
    out = content_blocks([{'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{bad_b64}'}}])
    assert len(out) == 1
    assert out[0]['type'] == 'text'
    assert 'invalid base64' in out[0]['text'].lower()


def test_anthropic_image_and_nested_tool_result_blocks_are_normalized():
    jpeg_b64 = _b64(JPEG_BYTES)
    bmp_b64 = _b64(BMP_BYTES)
    blocks = [
        {
            'type': 'image',
            'source': {'type': 'base64', 'media_type': 'image/png', 'data': jpeg_b64},
            'cache_control': {'type': 'ephemeral'},
        },
        {
            'type': 'image',
            'source': {'type': 'base64', 'media_type': 'image/png', 'data': bmp_b64},
            'cache_control': {'type': 'ephemeral'},
        },
        {
            'type': 'tool_result',
            'tool_use_id': 'toolu_1',
            'content': [
                {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': jpeg_b64}},
            ],
        },
    ]
    out = content_blocks(blocks)
    assert out[0] == {
        'type': 'image',
        'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': jpeg_b64},
        'cache_control': {'type': 'ephemeral'},
    }
    assert out[1]['type'] == 'text'
    assert 'image/bmp' in out[1]['text']
    assert out[1]['cache_control'] == {'type': 'ephemeral'}
    assert out[2]['content'][0]['source']['media_type'] == 'image/jpeg'


@pytest.mark.parametrize('part', [
    {'type': 'search_result', 'source': 'https://example.org', 'title': 'Forecast',
     'content': [{'type': 'text', 'text': 'Clear'}]},
    {'type': 'tool_reference', 'tool_name': 'forecast'},
])
def test_native_tool_result_preserves_non_image_parts_alongside_mislabeled_images(part):
    image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': _b64(JPEG_BYTES)}}
    block = {'type': 'tool_result', 'tool_use_id': 'toolu_1', 'content': [part, image]}

    out = content_blocks([block])[0]['content']

    assert out[0] == part and out[0] is not part
    assert out[1]['source']['media_type'] == 'image/jpeg'
    assert image['source']['media_type'] == 'image/png'
