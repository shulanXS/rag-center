"""Document restrictions narrow library access and survive content revisions."""

from .storage import rows, transaction


async def carry_restrictions(db, previous, target):
    """Carry restrictions to newly added library/document pairs when a document moves."""
    if previous is None or previous == target:
        return
    moves = await rows(
        db,
        """
        WITH old_docs AS (SELECT DISTINCT library,document FROM knowledge.chunk WHERE generation=%s),
             new_docs AS (SELECT DISTINCT library,document FROM knowledge.chunk WHERE generation=%s),
             added AS (SELECT * FROM new_docs EXCEPT SELECT * FROM old_docs)
        SELECT a.library,a.document,acl.readers FROM added a
        JOIN knowledge.document_acl acl ON a.document=acl.document AND a.library<>acl.library
        WHERE NOT EXISTS (SELECT 1 FROM new_docs n
                          WHERE (n.library,n.document)=(acl.library,acl.document))
          AND EXISTS (SELECT 1 FROM knowledge.chunk h
                      JOIN knowledge.outbox o ON o.generation=h.generation AND o.delivered
                      WHERE (h.library,h.document)=(acl.library,acl.document))
        """,
        (previous, target),
    )
    for move in moves:
        await db.execute(
            """
            INSERT INTO knowledge.document_acl AS dest(library,document,readers) VALUES(%s,%s,%s)
            ON CONFLICT(library,document) DO UPDATE SET readers=ARRAY(
                SELECT unnest(dest.readers) INTERSECT SELECT unnest(excluded.readers))
            """,
            (move["library"], move["document"], move["readers"]),
        )


async def set_readers(library: str, document: str, subjects: list[str] | None):
    """None inherits library access. An explicit empty list closes the document."""
    async with transaction() as db:
        await db.execute("SELECT 1 FROM knowledge.state FOR UPDATE")
        if subjects is None:
            await db.execute(
                "DELETE FROM knowledge.document_acl WHERE library=%s AND document=%s",
                (library, document),
            )
        else:
            await db.execute(
                """INSERT INTO knowledge.document_acl(library,document,readers) VALUES(%s,%s,%s)
                ON CONFLICT(library,document) DO UPDATE SET readers=excluded.readers""",
                (library, document, sorted(set(subjects))),
            )
