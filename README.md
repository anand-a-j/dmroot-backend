# verify code - 799

# TODO: always check TODO comments before production


# Create virtual environment (only once)
py -m venv .venv

# Activate it
.\.venv\Scripts\Activate.ps1

# Upgrade pip inside the virtual environment
python -m pip install --upgrade pip

# Install project dependencies
python -m pip install -r requirements.txt