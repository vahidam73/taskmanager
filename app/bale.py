from pathlib import PurePosixPath
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field


class Identity(BaseModel):
    id: int = Field(strict=True, gt=0, lt=2**63)
    first_name: str = ""
    is_bot: bool = False


class Chat(BaseModel):
    id: int = Field(strict=True)
    type: str


class Media(BaseModel):
    file_id: str = Field(min_length=1, max_length=1024)
    file_name: str | None = None
    file_size: int | None = None


class Message(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    sender: Identity | None = Field(default=None, alias="from")
    chat: Chat
    text: str | None = None
    photo: list[Media] = Field(default_factory=list)
    document: Media | None = None
    video: Media | None = None

    def attachment(self):
        if self.document:
            return self.document, "document"
        if self.video:
            return self.video, "video"
        if self.photo:
            return self.photo[-1], "photo"
        return None


class Callback(BaseModel):
    id: str
    sender: Identity = Field(alias="from")
    message: Message | None = None
    data: str | None = None


class Update(BaseModel):
    update_id: int = Field(strict=True, ge=0, lt=2**63)
    message: Message | None = None
    callback_query: Callback | None = None


class BaleError(Exception):
    def __init__(self, code=0, retry_after=0):
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"Bale request failed ({code})")


class FileLimitExceeded(ValueError):
    pass


class BaleClient:
    def __init__(self, token, http):
        self.token = token
        self.http = http

    def call(self, method, payload=None, *, files=None):
        endpoint = f"https://tapi.bale.ai/bot{self.token}/{method}"
        try:
            if files:
                response = self.http.post(endpoint, data=payload, files=files)
            else:
                response = self.http.post(endpoint, json=payload or {})
            body = response.json()
            if response.is_success and body.get("ok") is True:
                return body["result"]
            parameters = body.get("parameters") or {}
            raise BaleError(body.get("error_code", response.status_code), parameters.get("retry_after", 0))
        except (httpx.HTTPError, ValueError, AttributeError, KeyError):
            raise BaleError() from None

    def download(self, media, destination, limit):
        if media.file_size is not None and media.file_size > limit:
            raise FileLimitExceeded
        result = self.call("getFile", {"file_id": media.file_id})
        path = result.get("file_path", "")
        if not path or path.startswith("/") or ".." in PurePosixPath(path).parts:
            raise BaleError()
        url = f"https://tapi.bale.ai/file/bot{self.token}/{quote(path, safe='/')}"
        try:
            with self.http.stream("GET", url) as response:
                if not response.is_success:
                    raise BaleError(response.status_code)
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise FileLimitExceeded
                    destination.write(chunk)
        except httpx.HTTPError:
            raise BaleError() from None
