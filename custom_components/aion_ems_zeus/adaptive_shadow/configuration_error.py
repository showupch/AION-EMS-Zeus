"""Specific opt-in failures shared by native validation and the options flow."""


class ShadowConfigurationError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
