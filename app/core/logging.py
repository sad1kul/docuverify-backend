import logging


def log_dependency_error(service: str, error: Exception) -> None:
    # Driver messages can contain connection details.
    logging.getLogger("docuverify.health").warning(
        "%s check failed (%s)", service, type(error).__name__
    )
