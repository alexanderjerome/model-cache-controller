{
  description = "Central controller and host client for model weight caches";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" "x86_64-darwin" ];
    in {
      packages = nixpkgs.lib.genAttrs systems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          app = pkgs.python3Packages.buildPythonApplication {
            pname = "model-cache-controller";
            version = "0.1.0";
            pyproject = true;
            src = self;
            build-system = [ pkgs.python3Packages.setuptools ];
            nativeCheckInputs = [ pkgs.python3 ];
            checkPhase = "python -m unittest discover -s tests -v";
          };
        in {
          default = app;
          client = pkgs.symlinkJoin {
            name = "model-cache-client";
            paths = [ app ];
            nativeBuildInputs = [ pkgs.makeWrapper ];
            postBuild = ''
              wrapProgram $out/bin/model-cache --prefix PATH : \
                ${pkgs.lib.makeBinPath [ pkgs.python3Packages.huggingface-hub pkgs.ollama ]}
            '';
          };
        });
    };
}
