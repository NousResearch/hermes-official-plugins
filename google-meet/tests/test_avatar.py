import pytest

from google_meet_plugin.actions import avatar
from google_meet_plugin.control import Refused


def test_scoped_image_exclusive_output(meet_page, tmp_path):
    meet_page.set_content("""<div data-participant-id="a"><img alt="Alice"
        src="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='11'/%3E"></div>""")
    path = tmp_path / "photo.png"
    args = ["a", str(path)]
    with pytest.raises(Refused):
        avatar.run(meet_page, ["wrong", str(path)], None)
    data = avatar.run(meet_page, args, None)
    avatar.finish(data, args)
    assert path.read_bytes().startswith(b"\x89PNG")
    with pytest.raises(FileExistsError):
        avatar.finish(data, args)
