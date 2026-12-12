"""The failure body every local API route answers with, and the helpers routes declare it with."""

from fastapi import status

from omnissiah.local.config_service import View


class Problem(View):
    """Why a request failed.

    Attributes:
        detail: One line on what went wrong.
        problems: Every specific problem found, one line each; may be empty.
    """

    detail: str
    problems: tuple[str, ...] = ()


type Responses = dict[int | str, dict[str, object]]


def problems(*codes: int) -> Responses:
    """Declare the failure statuses a route answers with a `Problem` body.

    Args:
        *codes: The HTTP statuses.

    Returns:
        The route's extra OpenAPI responses.
    """
    return {code: {"model": Problem} for code in codes}


INVALID = status.HTTP_422_UNPROCESSABLE_CONTENT
NOT_FOUND = status.HTTP_404_NOT_FOUND
CONFLICT = status.HTTP_409_CONFLICT
FORBIDDEN = status.HTTP_403_FORBIDDEN
