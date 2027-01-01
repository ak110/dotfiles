from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

lazy import httpx

_STABLE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
_IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_DEPLOYMENT = re.compile(
    r"^\*\*最後に成功した配備の検証:\*\* `gh attestation verify "
    r"oci://ghcr\.io/ak110/glatasks@(sha256:[0-9a-f]{64}) "
    r"--repo ak110/GLATasks --signer-workflow ak110/GLATasks/\.github/workflows/deploy\.yaml "
    r"--source-digest ([0-9a-f]{40})` <!-- glatasks-deployed-image -->$",
    re.MULTILINE,
)
_ACCEPT_MANIFEST = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


@dataclass(frozen=True)
class PublicationRequirements:
    pypi_names: tuple[str, ...] = ()
    image: str | None = None
    zip_prefix: str | None = None
    deployment: bool = False


_REQUIREMENTS = {
    "ak110/pytilpack": PublicationRequirements(pypi_names=("pytilpack", "pytilpack2")),
    "ak110/pyfltr": PublicationRequirements(pypi_names=("pyfltr", "pyfltr2"), image="ak110/pyfltr"),
    "ak110/lc": PublicationRequirements(zip_prefix="lc-"),
    "ak110/gv": PublicationRequirements(zip_prefix="gv-"),
    "ak110/glatasks": PublicationRequirements(deployment=True),
}


class PublicationLookupError(Exception):
    pass


@dataclass(frozen=True)
class Publication:
    label: str
    present: bool | None
    diagnostic: str | None = None


def stable_release_tag(tag: str) -> bool:
    return _STABLE_TAG.fullmatch(tag) is not None


class PublicationReader:
    def __init__(
        self, client: httpx.Client, repository: str, *, read_pypi_name: Callable[[str], str], github_token: Callable[[], str]
    ) -> None:
        self._client = client
        self._repository = repository.lower()
        requirements = _REQUIREMENTS.get(self._repository)
        if requirements is None:
            raise PublicationLookupError(
                f"{repository} の配布先を確認できません。既存の公開手順で配布先と成果物を確認してください。"
            )
        self._requirements = requirements
        self._read_pypi_name = read_pypi_name
        self._github_token = github_token
        self._release_token: str | None = None
        self._image_token: str | None = None

    @property
    def _release_url(self) -> str:
        return f"https://api.github.com/repos/{self._repository}/releases"

    def _request(
        self, method: str, url: str, *, headers: dict[str, str] | None = None, params: dict[str, str] | None = None
    ) -> httpx.Response | None:
        try:
            release = url == self._release_url or url.startswith(f"{self._release_url}/tags/")
            if release and self._release_token is not None:
                headers = {"Authorization": f"Bearer {self._release_token}"}
            response = self._client.request(method, url, headers=headers, params=params)
            if release and response.status_code in {403, 429} and self._release_token is None:
                self._release_token = self._github_token()
                response = self._client.request(
                    method, url, headers={"Authorization": f"Bearer {self._release_token}"}, params=params
                )
        except httpx.RequestError as error:
            raise PublicationLookupError(f"接続に失敗しました（{type(error).__name__}）") from error
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise PublicationLookupError(f"HTTP {response.status_code}")
        return response

    def _get_json(self, url: str, *, params: dict[str, str] | None = None) -> Any:
        response = self._request("GET", url, params=params)
        if response is None:
            return None
        try:
            data = response.json()
        except ValueError as error:
            raise PublicationLookupError("応答をJSONとして読めません") from error
        if data is None:
            raise PublicationLookupError("空の応答です")
        return data

    def _pypi(self, package: str, tag: str) -> bool:
        data = self._get_json(f"https://pypi.org/pypi/{package}/{tag[1:]}/json")
        if data is None:
            return False
        files = data.get("urls") if isinstance(data, dict) else None
        if not isinstance(files, list) or any(not isinstance(file, dict) for file in files):
            raise PublicationLookupError("配布ファイルの一覧を読めません")
        formats = {
            file.get("packagetype")
            for file in files
            if isinstance(file.get("packagetype"), str)
            and file.get("yanked") is False
            and isinstance(file.get("size"), int)
            and file["size"] > 0
            and isinstance(file.get("url"), str)
            and file["url"].startswith("https://")
        }
        return {"bdist_wheel", "sdist"} <= formats

    def _registry_headers(self, image: str) -> dict[str, str]:
        if self._image_token is None:
            data = self._get_json("https://ghcr.io/token", params={"scope": f"repository:{image}:pull", "service": "ghcr.io"})
            token = data.get("token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token:
                raise PublicationLookupError("公開イメージの読み取りトークンを取得できません")
            self._image_token = token
        return {"Authorization": f"Bearer {self._image_token}", "Accept": _ACCEPT_MANIFEST}

    def _image(self, image: str, tag: str) -> bool:
        response = self._request("HEAD", f"https://ghcr.io/v2/{image}/manifests/{tag}", headers=self._registry_headers(image))
        if response is None:
            return False
        if not _IMAGE_DIGEST.fullmatch(response.headers.get("Docker-Content-Digest", "")):
            raise PublicationLookupError("バージョンの入ったマニフェストのダイジェストを確認できません")
        return True

    def _get_release(self, tag: str) -> dict[str, Any] | None:
        data = self._get_json(f"{self._release_url}/tags/{tag}")
        if data is None:
            return None
        if (
            not isinstance(data, dict)
            or data.get("tag_name") != tag
            or not isinstance(data.get("draft"), bool)
            or not isinstance(data.get("prerelease"), bool)
        ):
            raise PublicationLookupError("指定タグのRelease公開状態を読めません")
        if data["draft"] or data["prerelease"]:
            return None
        if not isinstance(data.get("published_at"), str) or not data["published_at"]:
            raise PublicationLookupError("Releaseの公開時刻を確認できません")
        return data

    def _zip(self, data: dict[str, Any], name: str) -> bool:
        assets = data.get("assets")
        if not isinstance(assets, list) or any(not isinstance(asset, dict) for asset in assets):
            raise PublicationLookupError("公開ファイルの一覧を読めません")
        return any(
            asset.get("name") == name
            and asset.get("state") == "uploaded"
            and isinstance(asset.get("size"), int)
            and asset["size"] > 0
            for asset in assets
        )

    def lookup(self, tag: str, commit: str) -> list[Publication]:
        checks: list[Publication] = []
        requirements = self._requirements
        try:
            release = self._get_release(tag)
        except PublicationLookupError as error:
            checks.append(Publication("GitHub Release", None, str(error)))
        else:
            checks.append(Publication("GitHub Release", release is not None))
            if requirements.zip_prefix is not None:
                name = f"{requirements.zip_prefix}{tag}.zip"
                try:
                    checks.append(Publication(name, release is not None and self._zip(release, name)))
                except PublicationLookupError as error:
                    checks.append(Publication(name, None, str(error)))
            if requirements.deployment:
                notes = release.get("body") if release is not None else None
                deployed = isinstance(notes, str) and any(source == commit for _, source in _DEPLOYMENT.findall(notes))
                checks.append(Publication("配備イメージのダイジェスト", deployed))
        if requirements.pypi_names:
            label = "PyPI"
            try:
                name = self._read_pypi_name(commit)
                if name not in requirements.pypi_names:
                    expected = "、".join(requirements.pypi_names)
                    raise PublicationLookupError(f"タグの [project].name が対象の配布名（{expected}）と一致しません")
                label = f"PyPI {name}"
                checks.append(Publication(label, self._pypi(name, tag)))
            except PublicationLookupError as error:
                checks.append(Publication(label, None, str(error)))
        if requirements.image is not None:
            label = f"GHCR {tag}"
            try:
                checks.append(Publication(label, self._image(requirements.image, tag)))
            except PublicationLookupError as error:
                checks.append(Publication(label, None, str(error)))
        return checks

    def confirm_first_release(self) -> None:
        # 認証すると公開前の下書きも返る。先頭が下書きでも後ろに公開済みのReleaseがあり得る。 pyfltr: allow-comment(外部制約)
        page = 1
        while True:
            data = self._get_json(self._release_url, params={"per_page": "100", "page": str(page)})
            if not isinstance(data, list) or any(not isinstance(item, dict) or item.get("draft") is not True for item in data):
                raise PublicationLookupError("対象履歴に安定版タグがありませんが、GitHub Releaseが空と確認できません")
            if len(data) < 100:
                break
            page += 1
        requirements = self._requirements
        for name in requirements.pypi_names:
            try:
                data = self._get_json(f"https://pypi.org/pypi/{name}/json")
            except PublicationLookupError as error:
                raise PublicationLookupError(f"PyPI {name} を確認できません: {error}") from error
            if data is not None:
                raise PublicationLookupError(f"対象履歴に安定版タグがありませんが、PyPI {name} に既存の配布情報があります")
        if requirements.image is not None:
            image = requirements.image
            response = self._request(
                "GET", f"https://ghcr.io/v2/{image}/tags/list", headers=self._registry_headers(image), params={"n": "1"}
            )
            if response is not None:
                try:
                    data = response.json()
                except ValueError as error:
                    raise PublicationLookupError("GHCRのタグ一覧を読めません") from error
                if not isinstance(data, dict) or data.get("tags") != []:
                    raise PublicationLookupError("対象履歴に安定版タグがありませんが、GHCRのバージョン一覧が空と確認できません")
