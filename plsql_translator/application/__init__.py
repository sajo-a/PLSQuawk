"""Application services shared by the CLI and the GUI.

Callers (cli.py, and later the GUI) use only these functions; they never drive
the parser, renderer or grouping modules directly. The services print nothing:
they return results, and each caller decides how to show them.
"""
