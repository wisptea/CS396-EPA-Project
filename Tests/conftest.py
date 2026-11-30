import os
import sys

# Let tests import app.py / prediction.py / analytics.py from the project root,
# whether pytest is started from the root or from the tests folder.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.dirname(__file__))
