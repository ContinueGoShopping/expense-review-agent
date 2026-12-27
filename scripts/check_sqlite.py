"""在镜像构建和本地验收时使用临时库检查实际 SQLite 能力。"""
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from app import database


def check():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "probe.sqlite3"
        database.initialize(path)  # 使用项目真实 STRICT、JSON 约束和生成列定义
        with database.connection(path, "rw") as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                value = db.execute("""
                    INSERT INTO reviews(review_id,owner,batch_id,snapshot_hash,rule_version,
                                        checked,issue_count,first_request_id)
                    VALUES ('probe','U1','B001',?,'probe',4,1,'probe')
                    RETURNING version, json_valid('{}'), json_type('{}')
                """, ("0"*64,)).fetchone()
                if value != (1, 1, "object"):
                    raise RuntimeError("SQLite 返回值不兼容")
                try:
                    db.execute("INSERT INTO batches VALUES ('missing','B001')")
                except sqlite3.IntegrityError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                        raise
                else:
                    raise RuntimeError("外键未生效")
            finally:
                db.execute("ROLLBACK")
            if db.execute("SELECT 1 FROM reviews").fetchone():
                raise RuntimeError("回滚未生效")
    print("SQLite", sqlite3.sqlite_version, "OK")


if __name__ == "__main__":
    check()
