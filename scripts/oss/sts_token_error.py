from urllib3.util.retry import Retry


STS_HTTP_RETRY = Retry(
    total=2,
    connect=0,
    read=0,
    status_forcelist=range(500, 600),
    allowed_methods={"GET"},
    backoff_factor=1,
    raise_on_status=False,
    respect_retry_after_header=False,
)


class StsTokenError(Exception):

    def __init__(self, status):
        """Initialize."""
        super(StsTokenError, self).__init__(status)
        self.status = status
