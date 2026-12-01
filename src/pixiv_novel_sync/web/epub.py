from __future__ import annotations

from flask import jsonify, request, send_file

from ..illustrations import export_images
from ..utils_naming import safe_name


def register_epub_routes(app, settings_provider, database_factory, storage_factory):
    @app.post("/api/dashboard/novels/export-epub")
    def export_novels_to_epub():
        from ..epub_exporter import create_epub_from_novel
        import zipfile
        import io

        data = request.get_json() or {}
        requested = data.get("novel_ids") if isinstance(data, dict) else None
        if not requested or not isinstance(requested, list):
            return jsonify({"error": "novel_ids required"}), 400
        novel_ids = []
        seen = set()
        for value in requested:
            if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
                value = int(value)
            if type(value) is not int or not 0 < value < 2**63:
                return jsonify({"error": "作品 ID 必须为正整数"}), 400
            if value not in seen:
                seen.add(value)
                novel_ids.append(value)
                if len(novel_ids) > 50:
                    return jsonify({"error": "每次最多导出 50 部不同作品"}), 400

        current_settings = settings_provider()
        db = database_factory(current_settings)
        storage = storage_factory(current_settings)

        try:
            if len(requested) == 1:
                # 单本小说直接返回EPUB
                novel_id = novel_ids[0]
                novel_data = db.get_novel_detail(novel_id)
                if not novel_data:
                    return jsonify({"error": "novel not found"}), 404
                text_content = novel_data.get("text_raw", "")
                if not text_content:
                    return jsonify({"error": "novel text not available"}), 400

                # 查找封面路径
                cover_path = None
                if novel_data.get("cover_url"):
                    cover_path = storage.get_novel_cover_path(novel_data)

                epub_bytes = create_epub_from_novel(novel_data, text_content, cover_path,
                                                    inline_images=export_images(db, current_settings, novel_id))
                filename = f"{safe_name(str(novel_data.get('title') or novel_id), str(novel_id))}.epub"

                return send_file(
                    io.BytesIO(epub_bytes),
                    mimetype="application/epub+zip",
                    as_attachment=True,
                    download_name=filename
                )
            else:
                # 多本小说打包为ZIP
                zip_buffer = io.BytesIO()
                skipped = []
                with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_STORED) as zf:
                    for novel_id in novel_ids:
                        novel_data = db.get_novel_detail(novel_id)
                        if not novel_data or not novel_data.get("text_raw"):
                            skipped.append(novel_id)
                            continue

                        cover_path = None
                        if novel_data.get("cover_url"):
                            cover_path = storage.get_novel_cover_path(novel_data)

                        epub_bytes = create_epub_from_novel(
                            novel_data, novel_data["text_raw"], cover_path,
                            inline_images=export_images(db, current_settings, novel_id),
                            image_budget=(32 * 1024**2) // len(novel_ids),
                        )
                        # 文件名带 _{novel_id}：同名作品（同一系列的「番外」、不同作者的同题作）不再互相覆盖
                        title = str(novel_data.get("title") or "").strip()
                        stem = f"{safe_name(title, str(novel_id))}_{novel_id}" if title else str(novel_id)
                        zf.writestr(f"{stem}.epub", epub_bytes)

                if len(skipped) == len(novel_ids):
                    return jsonify({"error": "所选作品均无可导出的正文", "skipped_novel_ids": skipped}), 422
                zip_buffer.seek(0)
                response = send_file(
                    zip_buffer,
                    mimetype="application/zip",
                    as_attachment=True,
                    download_name="novels.zip"
                )
                if skipped:
                    response.headers["X-Skipped-Novel-Ids"] = ",".join(map(str, skipped))
                return response
        finally:
            db.close()
