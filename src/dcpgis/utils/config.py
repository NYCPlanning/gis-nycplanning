import logging
import os
import re
from pathlib import Path

import yaml
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


class Config:
    def __init__(
        self,
        app_env: str,
        config_file_path: Path | str,
        config_file_name: str | None = None,
    ):
        self.app_env = app_env
        self.config_file_path = Path(config_file_path)
        self.config_file_name = config_file_name or f"{app_env}_config.yml"

    def get_config_from_yaml(self) -> dict:
        try:
            load_dotenv()
            config_path = self.config_file_path / self.config_file_name
            with config_path.open(mode="r", encoding="utf-8") as config:
                configs: dict = yaml.safe_load(config)
        except yaml.YAMLError:
            logger.exception("Error occurred while reading the configuration file")
            raise
        configs = self._expand_environment_variables(configs)
        logger.info("Configuration settings initialized")
        return configs

    @staticmethod
    def _expand_environment_variables(value):
        if isinstance(value, dict):
            return {
                key: Config._expand_environment_variables(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [Config._expand_environment_variables(item) for item in value]
        if isinstance(value, str):

            def replace_environment_variable(match: re.Match[str]) -> str:
                variable_name = match.group(1)
                try:
                    return os.environ[variable_name]
                except KeyError as error:
                    raise ValueError(
                        f"Environment variable is not set: {variable_name}"
                    ) from error

            return re.sub(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                replace_environment_variable,
                value,
            )
        return value

    def get_config_from_xlsx(self) -> dict:
        return {}
