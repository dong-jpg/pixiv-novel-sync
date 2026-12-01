from types import SimpleNamespace

from pixiv_novel_sync.ai.services.projects import AIProjectsMixin


def test_batch_preflight_does_not_load_chapter_bodies():
    calls = []
    database = SimpleNamespace(
        list_ai_chapter_refs=lambda project: [{'id': 2, 'chapter_number': 2}, {'id': 1, 'chapter_number': 1, 'title': '开场'}],
        close=lambda: calls.append('closed'),
    )
    service = SimpleNamespace(_db=lambda: database)
    stream = AIProjectsMixin.stream_chapters_pipeline(service, {'project_id': 1, 'chapter_ids': [2, 1]})
    first = next(stream)
    assert first.data == {'event': 'batch_start', 'total': 2}
    assert next(stream).data['title'] == '开场'
    assert calls == ['closed']
    stream.close()
