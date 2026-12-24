"""The durable copy of the census on a private Hugging Face dataset (`hf_dataset` in config.json).

push(store) uploads, in one commit:
  posts/venue=<v>/month=<YYYY-MM>.parquet   every post, one file per venue and month (only months that changed)
  threads.parquet, daily.parquet, topics.parquet, interviews.parquet
  census.db.gz                              the working SQLite database (restored by the workflow at the next run)
History is squashed once a day so repeated DB snapshots don't pile up. Needs env HF_TOKEN (write); without it this is
a no-op. restore(path) downloads census.db.gz and unpacks it (used by the workflow before falling back to git).
"""
import gzip
import os
import shutil
import sys
import tempfile

from .util import CFG, log, now

POST_COLS = ["uid", "venue", "post_id", "thread", "author", "author_meta", "body", "ts", "ts_utc", "title", "parent_uid",
             "lang", "chash", "url", "fetched_at", "own", "tag"]


def _repo():
    return CFG.get("hf_dataset", "vigji/agent-census-data")


def _table(store, sql, *args):
    import pyarrow as pa
    cur = store.c.execute(sql, args)
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    return pa.table({c: [r[i] for r in rows] for i, c in enumerate(cols)})


def push(store, db_path=None):
    tok = os.environ.get("HF_TOKEN")
    if not tok:
        log("hf push: no HF_TOKEN, skipped")
        return 0
    import pyarrow.parquet as pq
    from huggingface_hub import CommitOperationAdd, HfApi
    api = HfApi(token=tok)
    repo = _repo()
    api.create_repo(repo, repo_type="dataset", private=True, exist_ok=True)
    # a new column goes into every partition, not only the ones with new posts
    since = (store.get("hf_pushed_at") or "") if store.get("hf_post_cols") == POST_COLS else ""
    started = now()
    changed = store.q("""select distinct venue, substr(coalesce(nullif(ts_utc,''), fetched_at),1,7) m from posts
                         where fetched_at > ? or updated_at > ?""", since, since)
    tmp = tempfile.mkdtemp(prefix="census-hf-")
    ops = []
    try:
        for r in changed:
            t = _table(store, f"""select {','.join(POST_COLS)} from posts where venue=? and
                                 substr(coalesce(nullif(ts_utc,''), fetched_at),1,7)=? order by ts_utc""", r["venue"], r["m"])
            rel = f"posts/venue={r['venue']}/month={r['m']}.parquet"
            p = os.path.join(tmp, rel.replace("/", "__"))
            pq.write_table(t, p, compression="zstd")
            ops.append(CommitOperationAdd(rel, p))
        for name, sql in (("threads", "select * from threads"), ("daily", "select * from daily"),
                          ("topics", "select * from topics"), ("venue_caps", "select * from venue_caps"), ("author_meta_log", "select * from author_meta_log"),
                          ("interviews", "select key, venue, handle, ident, asked_at, rounds, done, learned, poll, answer_at, answer from interviews")):
            try:
                t = _table(store, sql)
            except Exception:  # noqa: BLE001 - table not there yet
                continue
            p = os.path.join(tmp, f"{name}.parquet")
            pq.write_table(t, p, compression="zstd")
            ops.append(CommitOperationAdd(f"{name}.parquet", p))
        db = db_path or store.c.execute("pragma database_list").fetchone()[2]
        # mark the push inside the snapshot itself, so the next run (which restores this snapshot) only re-sends
        # partitions that changed after it; undone below if the upload fails
        cols_before = store.get("hf_post_cols")
        store.set("hf_pushed_at", started)
        store.set("hf_post_cols", POST_COLS)
        store.commit()
        gz = os.path.join(tmp, "census.db.gz")
        with open(db, "rb") as f, gzip.open(gz, "wb", compresslevel=6) as g:
            shutil.copyfileobj(f, g, 1 << 20)
        ops.append(CommitOperationAdd("census.db.gz", gz))
        try:
            api.create_commit(repo, ops, commit_message=f"census {started[:16]}Z: {len(changed)} post partitions", repo_type="dataset")
        except Exception:
            store.set("hf_pushed_at", since)
            store.set("hf_post_cols", cols_before)
            store.commit()
            raise
        day = started[:10]
        if store.get("hf_squashed_day") != day:
            api.super_squash_history(repo, repo_type="dataset", commit_message=f"squash {day}")
            store.set("hf_squashed_day", day)
        store.commit()
        log(f"hf push: {len(ops)} files to {repo} ({len(changed)} post partitions, db {os.path.getsize(gz) / 1e6:.0f} MB)")
        return len(ops)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def restore(path):
    """Download census.db.gz from the dataset into `path`. Returns True on success."""
    tok = os.environ.get("HF_TOKEN")
    if not tok:
        return False
    from huggingface_hub import hf_hub_download
    try:
        gz = hf_hub_download(_repo(), "census.db.gz", repo_type="dataset", token=tok)
    except Exception as e:  # noqa: BLE001 - first run, or HF down: the caller falls back to git
        print(f"hf restore failed: {e!r}", file=sys.stderr)
        return False
    with gzip.open(gz, "rb") as g, open(path, "wb") as f:
        shutil.copyfileobj(g, f, 1 << 20)
    return True


if __name__ == "__main__":      # python -m census.hfstore restore data/census.db
    if sys.argv[1:2] == ["restore"]:
        sys.exit(0 if restore(sys.argv[2]) else 1)
