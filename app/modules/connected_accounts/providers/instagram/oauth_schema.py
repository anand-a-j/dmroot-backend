from pydantic import BaseModel


class AuthorizeResponse(BaseModel):
    """The frontend sends the browser to this URL to start connecting."""

    authorization_url: str
