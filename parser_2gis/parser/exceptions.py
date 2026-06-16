class ParserException(Exception):
    pass


class UnsupportedParserUrl(ParserException):
    """Raises when parser received a URL outside supported 2GIS routes."""
    pass


__all__ = [
    'ParserException',
    'UnsupportedParserUrl',
]
