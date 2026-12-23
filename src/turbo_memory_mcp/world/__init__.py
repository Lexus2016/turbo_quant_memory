"""The symbolic world model: what an agent learned about its work, checked and compressed by the server.

``schema`` defines the model, ``store`` keeps it, ``episodes`` and ``ops``
change it. The server never calls a language model: the agent proposes, the
server checks evidence, versions and duplicates, and computes every status.
"""
