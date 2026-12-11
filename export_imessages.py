"""Open the HPi iMessage Exporter window.

Run from this folder:

    python export_imessages.py

The modules next to this file do the work. Nothing in this tool contacts a
network service. Install the libraries listed in requirements.txt first.
"""

from imessage_export.gui import main

if __name__ == "__main__":
    main()
