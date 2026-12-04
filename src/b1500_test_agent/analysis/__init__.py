"""Analysis of archived runs: datasets, quality, extraction methods and plots (registry ``ANALYSIS_METHODS``).

Ad-hoc use from agent scripts in ``work/`` (run folders are written only by the server)::

    import b1500_test_agent.analysis as a
    d = a.load_run("S20261117T063012Z-7f3a")
    report = a.assess_quality(d, primary=a.primary_columns(d))
    vth = a.vth_linear_extrapolation(d)    # value=None with outcome "refused"/"failed" and an error message
    pngs = a.plot_iv(d, scale="log")       # PNGs under work/<run_id>/plots/
    out_dir = a.work_dir_for(d.run_id)

Errors: an exception means the call cannot be served (``RunNotFoundError``, ``RunFormatError``,
``InvalidInputError``); data without a trustworthy value give an ``ExtractionResult`` with ``outcome`` ``refused``
or ``failed``. The public names are each module's ``__all__``.
"""

from b1500_test_agent.analysis.cv import *
from b1500_test_agent.analysis.cv_variants import *
from b1500_test_agent.analysis.dataset import *
from b1500_test_agent.analysis.diode import *
from b1500_test_agent.analysis.dit import *
from b1500_test_agent.analysis.errors import *
from b1500_test_agent.analysis.fefet import *
from b1500_test_agent.analysis.leakage import *
from b1500_test_agent.analysis.model import *
from b1500_test_agent.analysis.mosfet import *
from b1500_test_agent.analysis.mosfet_family import *
from b1500_test_agent.analysis.noise import *
from b1500_test_agent.analysis.nvm import *
from b1500_test_agent.analysis.plots import *
from b1500_test_agent.analysis.pund import *
from b1500_test_agent.analysis.qscv import *
from b1500_test_agent.analysis.quality import *
from b1500_test_agent.analysis.registry import *
from b1500_test_agent.analysis.reliability import *
from b1500_test_agent.analysis.resistor import *
from b1500_test_agent.analysis.spectrum import *
from b1500_test_agent.analysis.spice import *
from b1500_test_agent.analysis.stress import *
