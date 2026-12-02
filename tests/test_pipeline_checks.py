from clipping_ai.pipeline.checks import check_clip

BASE = {
    "source_channel": "Amgad Samir",
    "title": "درس عن الصبر",
    "description": "من قناة Amgad Samir",
    "duration": 60,
    "transcript": "الصبر جميل",
}


def run(**over):
    clip = {**BASE, **over}
    return check_clip(
        clip,
        allowed_sources={"amgad samir"},
        allowed_sources_only=True,
        banned_keywords=("spam",),
        max_clip_seconds=90,
    )


def test_good_clip_passes():
    assert run().passed


def test_fail_closed_cases():
    assert not run(source_channel="").passed
    assert not run(source_channel="Someone Else").passed
    assert not run(description="no credit").passed
    assert not run(duration=None).passed
    assert not run(duration=120).passed


def test_content_screens():
    assert not run(title="حكم الموسيقى").passed
    assert not run(transcript="this is spam").passed
    assert not run(title="درس [music]").passed
