"""Entry point for the "Static Fire Station" Mac app."""
from staticfire.appsupport import app_config_path
from staticfire.station import main

if __name__ == "__main__":
    main(default_config=str(app_config_path()))
