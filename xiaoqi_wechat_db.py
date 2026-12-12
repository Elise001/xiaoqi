"""Share the bot's verified WeChat database with modules that need to read it."""

_db = None


def bind(db):
    global _db
    _db = db


def current():
    return _db
