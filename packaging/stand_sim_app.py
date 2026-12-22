"""Entry point for the "Burny McBurnface Stand Simulator" Mac app."""
from staticfire.appsupport import app_config_path
from staticfire.stand_gui import main

if __name__ == "__main__":
    main(default_config=str(app_config_path()), force_sim=True)
