"""Examples for the API documentation (/docs).

They tell one story, so they can be tried in order: create `artworks`, fill it, search
it. Its vectors have 4 and 3 numbers to stay readable; real ones have hundreds.
"""

from typing import Any

from fastapi import Body, Path

type Example = dict[str, Any]


def bodies(**examples: tuple[str, str, Example]) -> Any:
    """Examples of a request body: name=(summary, description, value)."""
    return Body(
        openapi_examples={
            name: {"summary": summary, "description": description, "value": value}
            for name, (summary, description, value) in examples.items()
        }
    )


def path(value: str) -> Any:
    return Path(openapi_examples={value: {"value": value}})


def answer(value: Example) -> dict[int | str, dict[str, Any]]:
    """What a successful request returns."""
    return {200: {"content": {"application/json": {"example": value}}}}


CREATE_TABLE = bodies(
    vectors=(
        "A table with two vectors",
        "`dim` is how many numbers your model returns, often 512 or 768. It is 4 and 3 here to "
        "keep the examples short.",
        {
            "name": "artworks",
            "key": "id",
            "columns": {
                "id": "int64",
                "title": "string",
                "artist": "string",
                "year": "int32",
                "tags": "list<string>",
            },
            "vectors": {
                "image": {"dim": 4, "metric": "cosine"},
                "text": {"dim": 3, "metric": "cosine"},
            },
            "indexes": {"artist": {"type": "bitmap"}},
        },
    ),
    metadata=(
        "A table without vectors",
        "Vectors can be added later.",
        {"name": "artists", "key": "name", "columns": {"name": "string", "born": "date"}},
    ),
)

SET_KEY = bodies(key=("Use `id` as the key", "Only for a table without a key.", {"key": "id"}))

UPSERT = bodies(
    full=(
        "Add rows with their vectors",
        "A vector is a field like any other: its name, then exactly `dim` numbers. The second row "
        "has no `text` vector yet, which is allowed.",
        {
            "rows": [
                {
                    "id": 1,
                    "title": "Impression, Sunrise",
                    "artist": "Claude Monet",
                    "year": 1872,
                    "tags": ["oil", "harbour"],
                    "image": [0.12, -0.45, 0.33, 0.08],
                    "text": [0.71, 0.02, -0.19],
                },
                {
                    "id": 2,
                    "title": "The Dance Class",
                    "artist": "Edgar Degas",
                    "year": 1874,
                    "tags": ["oil", "ballet"],
                    "image": [0.05, 0.61, -0.27, 0.4],
                },
            ]
        },
    ),
    vector_only=(
        "Add a vector to an existing row",
        "Send the key and the vector. The other fields and vectors of row 2 **are kept**.",
        {"rows": [{"id": 2, "text": [0.15, 0.48, 0.36]}]},
    ),
    metadata_only=(
        "Change one field of an existing row",
        "Everything else in row 1, vectors included, **is kept**.",
        {"rows": [{"id": 1, "year": 1873}]},
    ),
    clear=(
        "Empty a field",
        "`null` erases a value. Leaving the field out keeps it.",
        {"rows": [{"id": 1, "text": None}]},
    ),
    no_wait=(
        "Do not wait until the rows are saved",
        "Answers `queued` at once. Queued rows are lost if the server crashes before saving them.",
        {
            "rows": [{"id": 3, "title": "Olympia", "image": [0.3, 0.1, 0.22, -0.5]}],
            "wait": False,
        },
    ),
)

GET_ROWS = bodies(
    all=(
        "All columns",
        "Vectors are left out. No row has the key 99: its result is `null`.",
        {"keys": [2, 1, 99]},
    ),
    vectors=("Chosen columns", "Name a vector to get it.", {"keys": [1], "select": ["image"]}),
)

DELETE_ROWS = bodies(
    keys=("By key", "", {"keys": [1, 2]}),
    filter=("By filter", "A SQL condition.", {"filter": "year < 1800 AND artist IS NOT NULL"}),
)

_SEARCH_BY_VECTOR = {
    "vector": "image",
    "query": [0.1, -0.4, 0.3, 0.1],
    "filter": "year > 1800",
    "limit": 10,
}

SEARCH = bodies(
    vector=(
        "Nearest to a vector, with a filter",
        "`_distance` in the results: the smaller, the closer.",
        _SEARCH_BY_VECTOR,
    ),
    similar=(
        "Rows similar to a row",
        "Uses the vector already saved for row 1, which is left out of the results.",
        {"vector": "image", "key": 1, "limit": 5},
    ),
    rows=(
        "List rows, without a vector",
        "Also shows how to get a vector back: name it in `select`.",
        {"filter": "artist = 'Claude Monet'", "select": ["id", "title", "image"], "limit": 50},
    ),
    precise=(
        "More accurate results from an index",
        'Higher `nprobes` and `refine_factor` are slower and find more. `"exact": true` skips the '
        "index and reads the whole table.",
        {"vector": "image", "query": [0.1, -0.4, 0.3, 0.1], "nprobes": 50, "refine_factor": 10},
    ),
)

SEARCH_BATCH = bodies(
    two=(
        "Two searches at once",
        "Results come in the same order.",
        {"searches": [_SEARCH_BY_VECTOR, {"vector": "image", "key": 2, "limit": 5}]},
    )
)

COUNT = bodies(
    filter=("Rows matching a filter", "", {"filter": "year BETWEEN 1870 AND 1880"}),
    all=("All rows", "", {}),
)

SCROLL = bodies(
    all=(
        "First page, all columns",
        "Vectors are left out. For the next page, send only the `cursor` of the answer.",
        {},
    ),
    vectors=(
        "First page, with a vector",
        "The next pages keep this `select` and this `limit`.",
        {"select": ["id", "image"], "limit": 500},
    ),
)

ADD_COLUMN = bodies(column=("A text column", "Empty in existing rows.", {"type": "string"}))

ADD_VECTOR = bodies(
    vector=(
        "A vector of 3 numbers",
        "Empty in existing rows: fill it by sending the key and the vector to `rows`.",
        {"dim": 3, "metric": "cosine"},
    )
)

PUT_INDEX = bodies(
    metadata=(
        "On a column",
        "`btree` or `bitmap`; `label_list` for lists. "
        "For a vector: `ivf_pq`, `ivf_hnsw_sq`, `ivf_flat` or `ivf_rq`.",
        {"type": "btree"},
    ),
)

OPTIMIZE = bodies(
    normal=("Keep the last 24 hours of versions", "The body can also be left out.", {}),
    free=(
        "Free space now",
        "Keeps only the last minute of versions. Searches running for longer may fail.",
        {"keep_seconds": 60},
    ),
)

SAVED = answer({"status": "saved"}) | {
    202: {
        "description": "Accepted, but only in memory so far",
        "content": {"application/json": {"example": {"status": "queued"}}},
    }
}

_FOUND = {
    "id": 1,
    "title": "Impression, Sunrise",
    "artist": "Claude Monet",
    "year": 1872,
    "tags": ["oil", "harbour"],
    "_distance": 0.0049,
}
FOUND = answer({"rows": [_FOUND]})
FOUND_BATCH = answer({"results": [{"rows": [_FOUND]}, {"rows": []}]})
GOT = answer(
    {
        "rows": [
            {"id": 2, "title": "The Dance Class"},
            {"id": 1, "title": "Impression, Sunrise"},
            None,
        ]
    }
)
DELETED = answer({"deleted": 2})
COUNTED = answer({"count": 2})
SCROLLED = answer(
    {"rows": [{"id": 1, "title": "Impression, Sunrise"}], "cursor": "eyJ0YWJsZSI6..."}
)
