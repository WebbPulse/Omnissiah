"""AWS-backed secret reading and signing, over boto3-shaped client protocols.

No module imports boto3: each takes a client with the shape of boto3's, so a real
`boto3.client("secretsmanager")`, `boto3.client("ssm")` or `boto3.client("kms")` plugs in
at wiring time and tests pass in-memory clients.
"""

from omnissiah.adapters.aws.kms import (
    DIGEST_MESSAGE_TYPE,
    KMS_SIGNING_ALGORITHM,
    KmsClient,
    KmsDigestSigner,
)
from omnissiah.adapters.aws.parameter_store import (
    ParameterStoreClient,
    ParameterStoreError,
    ParameterStoreReader,
)
from omnissiah.adapters.aws.secrets_manager import SecretsManagerClient, SecretsManagerReader

__all__ = [
    "DIGEST_MESSAGE_TYPE",
    "KMS_SIGNING_ALGORITHM",
    "KmsClient",
    "KmsDigestSigner",
    "ParameterStoreClient",
    "ParameterStoreError",
    "ParameterStoreReader",
    "SecretsManagerClient",
    "SecretsManagerReader",
]
