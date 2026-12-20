"""Money at the API boundary: whole minor units (piastres, cents), never floats."""

from typing import Annotated

from pydantic import Field, StrictInt

BIGINT_MAX = 2**63 - 1

# StrictInt: plain int would quietly turn 10.0 or "10" into 10. Postgres would also round 10.5
# into a BIGINT column without complaint, so this is the only place a float gets stopped.
Amount = Annotated[StrictInt, Field(gt=0, le=BIGINT_MAX)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
