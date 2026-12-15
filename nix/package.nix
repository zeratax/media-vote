{
  lib,
  python3Packages,
}:
python3Packages.buildPythonApplication {
  pname = "media-vote";
  version = "0.1.0";
  pyproject = true;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      ../README.md
      ../LICENSE
      ../media_vote
      ../tests
    ];
  };

  build-system = [ python3Packages.setuptools ];
  dependencies = with python3Packages; [
    flask
    waitress
    cryptography
  ];

  nativeCheckInputs = [ python3Packages.pytestCheckHook ];
  # The tests start local HTTP servers on 127.0.0.1 and use a temporary library on disk.
  __darwinAllowLocalNetworking = true;

  pythonImportsCheck = [ "media_vote" ];

  meta = {
    description = "Jellyfin users rate what they watched; deletions are approved one title at a time and done by Radarr/Sonarr";
    license = lib.licenses.mit;
    mainProgram = "media-vote";
    platforms = lib.platforms.linux;
  };
}
