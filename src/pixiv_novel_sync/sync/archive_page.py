from __future__ import annotations

from collections import defaultdict


def load_archive_page(db, identifiers):
    rows, images = {}, defaultdict(list)
    identifiers = list(identifiers)
    for start in range(0, len(identifiers), 400):
        chunk = identifiers[start:start + 400]
        marks = ','.join('?' for unused in chunk)
        for row in db.conn.execute(f"""SELECT n.novel_id,n.title,n.caption,n.user_id,n.restrict_value,
            n.cover_url,n.archive_dir,u.name AS author_name,t.has_content,
            EXISTS(SELECT 1 FROM sync_watermarks WHERE sync_type='bookmark_scope_move'
                AND key=CAST(n.novel_id AS TEXT)) AS scope_pending,
            EXISTS(SELECT 1 FROM assets a WHERE a.novel_id=n.novel_id AND a.remote_url=n.cover_url
                AND coalesce(a.file_hash,'')!='') AS cover_recorded
            FROM novels n LEFT JOIN novel_texts t USING(novel_id) LEFT JOIN users u USING(user_id)
            WHERE n.novel_id IN ({marks})""", chunk):
            rows[row['novel_id']] = row
        for row in db.conn.execute(f"""SELECT i.novel_id,i.marker,i.remote_url,a.asset_id,a.local_path,
            n.restrict_value,n.archive_dir FROM novel_illustrations i JOIN novels n USING(novel_id)
            LEFT JOIN assets a ON a.novel_id=i.novel_id AND a.remote_url=i.remote_url
                AND a.asset_type='inline_image' AND coalesce(a.file_hash,'')!=''
            WHERE i.novel_id IN ({marks})""", chunk):
            images[row['novel_id']].append(dict(row))
    return rows, images
