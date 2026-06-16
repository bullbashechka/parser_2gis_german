from pychrome.exceptions import UserAbortException as ChromeUserAbortException
from pychrome.exceptions import RuntimeException as ChromeRuntimeException


class ChromeException(Exception):
    pass


class ChromePathNotFound(ChromeException):
    def __init__(self, msg: str = 'Chrome браузер не найден', *args, **kwargs) -> None:
        super().__init__(msg, *args, **kwargs)


class StaleNodeError(ChromeException):
    """DOM-узел протух (2GIS пере-рендерил список) до того, как мы успели по нему кликнуть."""


__all__ = [
    'ChromeUserAbortException',
    'ChromeRuntimeException',
    'ChromeException',
    'ChromePathNotFound',
    'StaleNodeError',
]
