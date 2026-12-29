"""How an agent is installed on another machine, as the admin API says it."""

from typing import Literal

from pydantic import BaseModel, Field


class AgentInstall(BaseModel):
    """What starts an agent on a machine of its own. It holds no registration key: an
    admin makes one, and it is written into the file on that machine."""

    image: str = Field(description="The agent's image, of the server's own release")
    version: str
    server_url: str = Field(
        description="Where the agent reports: `server_url` as asked for, else the "
        "address this call reached the server at"
    )
    key_variable: str = Field(description="The variable that takes a registration key")
    network_mode: Literal["host"] = Field(
        description="`host`, so that the agent sees the machine's network as it is"
    )
    data_volume: str = Field(
        description="Where the agent keeps its credentials: they last as long as it does"
    )
    compose: str = Field(description="A whole compose.yml")
    steps: list[str]
    warnings: list[str]
