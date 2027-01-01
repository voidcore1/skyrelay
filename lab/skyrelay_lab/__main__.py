"""The lab's command line, started by the script `lab/lab`."""
import sys

USAGE = """\
lab: there are no commands yet. An experiment will be started with
  lab run EXPERIMENT.yaml
"""

sys.stderr.write(USAGE)
sys.exit(2)
