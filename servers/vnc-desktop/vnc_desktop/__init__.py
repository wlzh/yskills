"""vnc-desktop: drive a Mac desktop over VNC from an agent, with guards.

Implementation of the spec in docs/vnc-agent-desktop.md (lycfyi/yskills),
adapted for an Intel Mac targeting its own screen (no Tart; Screen Sharing
on localhost) and for any Mac reachable over ssh.
"""

__version__ = "0.1.0"
