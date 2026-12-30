"""The harnesses of one computer, as Nexus uses them.

``ConsoleHost`` does the work on the computer that has the harness. Nexus uses
it directly for its own computer. For another computer the Connector lends it
through ``link``, and Nexus has the same operations in ``remote.RemoteHost``.
"""
