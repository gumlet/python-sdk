# File generated from our OpenAPI spec by Scalar. See README.md for details.

from typing import List, Optional
from typing_extensions import TypeAlias

from .._models import BaseModel

__all__ = ["VideoPlaylistListAllResponse", "VideoPlaylistListAllResponseItem"]


class VideoPlaylistListAllResponseItem(BaseModel):
    id: str
    """Playlist ID"""

    collection_id: Optional[str] = None
    """
    Deprecated. Use `workspace_id` instead. Still accepted for backwards compatibility.
    
    Deprecated.
    """

    title: Optional[str] = None
    """Title of the playlist"""

    description: Optional[str] = None
    """Description of the playlist"""

    player_config: Optional[object] = None
    """Player configuration for the playlist"""

    workspace_id: Optional[str] = None
    """Workspace ID"""


VideoPlaylistListAllResponse: TypeAlias = List[VideoPlaylistListAllResponseItem]
