"""FLEX command builders and constants, the only home of FLEX mnemonics in string literals.

One module per instrument family (``core``, ``smu``, ``sampling``, ``pulsed``, ``search``, ``qscv``, ``cmu``,
``spgu``, ``switch``); the package exposes each module's public names, so callers write
``from b1500_test_agent.driver import flex`` and ``flex.dv(...)``. Builders are pure (syntax and domain checks only,
never policy) and return one command per string; ``alw``/``als`` return the command header and the binary block that
follows it. Every builder docstring cites the Programming Guide page of its syntax.
"""

from b1500_test_agent.driver.flex.cmu import *
from b1500_test_agent.driver.flex.core import *
from b1500_test_agent.driver.flex.pulsed import *
from b1500_test_agent.driver.flex.qscv import *
from b1500_test_agent.driver.flex.sampling import *
from b1500_test_agent.driver.flex.search import *
from b1500_test_agent.driver.flex.smu import *
from b1500_test_agent.driver.flex.spgu import *
from b1500_test_agent.driver.flex.switch import *
