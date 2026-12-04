"""Run this BEFORE switching the site back to an older branch (such as fix-frozen-upload).

This version stores each approved correction twice: its formatted HTML in the page_html table
(for display) and its plain text in the archives table (for search). Older versions expect the
HTML in the archives table, and would otherwise show corrected pages without paragraphs or bold.

What it does:
  - puts each correction's HTML back into the archives table, as older versions expect;
  - removes those page_html rows, so this version moves them again if you switch back to it.
Everything else (books, pages, suggestions, admin accounts) is left as it is; older versions
simply ignore the extra tables and columns this version added.

Usage (stop the server first, run it in the project folder):
    python3 prepare_switch_back.py
"""
import os
import sqlite3
import sys

DB = "archives.db"

def main():
    if not os.path.exists(DB):
        sys.exit(f"{DB} not found. Run this in the project folder.")
    conn = sqlite3.connect(DB, timeout=15)
    try:
        has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'page_html'").fetchone()
        if not has_table:
            print("Nothing to do: no corrections are stored in the new format.")
            return
        rows = conn.execute("SELECT book_id, page_number, html FROM page_html").fetchall()
        restored = 0
        for book_id, page_number, html in rows:
            cur = conn.execute(
                "UPDATE archives SET word = ? WHERE book_id = ? AND page_number = ? "
                "AND left = 0 AND top = 0 AND width = 0 AND height = 0",
                (html, book_id, page_number))
            restored += cur.rowcount
        conn.execute("DELETE FROM page_html")
        conn.commit()
        print(f"Done: {restored} corrected page(s) restored to the format older versions use.")
        print("You can now switch branches, for example:  git switch fix-frozen-upload")
    except Exception as e:
        conn.rollback()
        sys.exit(f"Nothing was changed, because of an error: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    main()
