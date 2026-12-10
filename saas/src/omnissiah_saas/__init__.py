"""The hosted Omnissiah SaaS layer: hosting, tenancy, billing and the control plane.

This package depends on the self-installable `omnissiah` package and is the only place in
the repository allowed to depend on WebbPulse packages. `omnissiah` never imports it back.
"""

from typing import Final

CORE_DISTRIBUTION: Final = "omnissiah"
"""The self-installable distribution this layer builds on."""
