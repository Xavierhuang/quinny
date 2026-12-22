import sys

# In a frozen build sys.executable points back to this binary. Handle the
# verification subprocess here so it can use the bundled pytest runner.
if sys.argv[1:3] == ["-m", "pytest"]:
    import pytest
    sys.exit(pytest.main(sys.argv[3:]))

from quinny.cli import main
sys.exit(main())
