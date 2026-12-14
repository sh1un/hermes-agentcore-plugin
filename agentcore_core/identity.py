"""Request user-scoped tokens and register sign-in with the platform."""
import json
from urllib.parse import urlsplit

from .connections import ConnectionRejected


class AgentCoreIdentity:
    def __init__(self, settings, session_factory, http):
        self.region = settings["region"]
        self.workload = settings["workload"]
        self.return_url = settings["return_url"]
        self.settings, self.session_factory, self.http = settings, session_factory, http

    def validate_url(self, value):
        u = urlsplit(value)
        if (u.scheme != "https" or u.hostname != f"bedrock-agentcore.{self.region}.amazonaws.com"
                or u.username or u.password or u.port not in (None, 443)
                or u.path != "/identities/oauth2/authorize"):
            raise ValueError("Unexpected OAuth endpoint")

    def token(self, identity, provider, state=None, session=None, *, force_authentication=False):
        if type(force_authentication) is not bool:
            raise ValueError("Force authentication must be a boolean")
        if force_authentication and (not state or session is not None):
            raise ValueError("Forced authentication must start a new session")
        client = self.session_factory().client("bedrock-agentcore", region_name=self.region)
        workload = client.get_workload_access_token_for_user_id(
            workloadName=self.workload, userId=identity.subject)["workloadAccessToken"]
        args = dict(workloadIdentityToken=workload, resourceCredentialProviderName=provider.credential_provider,
                    scopes=list(provider.scopes), oauth2Flow="USER_FEDERATION",
                    resourceOauth2ReturnUrl=self.return_url, customParameters=dict(self.settings["custom_parameters"]))
        if force_authentication:
            args["forceAuthentication"] = True
        if state:
            args["customState"] = state
        if session:
            args["sessionUri"] = session
        return client.get_resource_oauth2_token(**args)

    def register_binding(self, identity, session, state):
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        data = json.dumps({"user_id": identity.subject, "session_uri": session, "state": state}).encode()
        credentials = self.session_factory().get_credentials().get_frozen_credentials()
        request = AWSRequest(method="POST", url=self.settings["binding_api_url"], data=data,
                             headers={"Content-Type": "application/json"})
        SigV4Auth(credentials, "execute-api", self.region).add_auth(request)
        response = self.http.post(self.settings["binding_api_url"], content=data, headers=dict(request.headers))
        response.raise_for_status()
        if response.status_code != 201:
            raise ConnectionRejected("Binding registration failed")
