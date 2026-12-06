{ icedosLib, lib, ... }:

{
  options.icedos.applications.protonvpn-cli =
    let
      inherit (icedosLib)
        mkBoolOption
        mkStrListOption
        mkStrOption
        ;

      inherit (lib) importTOML;

      inherit ((importTOML ./config.toml).icedos.applications.protonvpn-cli)
        connect
        desktop-entry
        kde
        plaintextKeyring
        settings
        ;
    in
    {
      plaintextKeyring = mkBoolOption { default = plaintextKeyring; };

      connect = {
        country = mkStrOption { default = connect.country; };
        city = mkStrOption { default = connect.city; };
        p2p = mkBoolOption { default = connect.p2p; };
        securecore = mkBoolOption { default = connect.securecore; };
        tor = mkBoolOption { default = connect.tor; };
        random = mkBoolOption { default = connect.random; };
      };

      desktop-entry = {
        enable = mkBoolOption { default = desktop-entry.enable; };
        countries = mkStrListOption { default = desktop-entry.countries; };
      };

      kde = {
        # Plasma 6 applet, installed only with Plasma; its favorite buttons reuse desktop-entry.countries.
        widget = mkBoolOption { default = kde.widget; };

        # Show the widget in the system tray by default. It stays listed in tray settings either way.
        tray = mkBoolOption { default = kde.tray; };
      };

      settings = {
        netshield = {
          malware = mkBoolOption { default = settings.netshield.malware; };
          full = mkBoolOption { default = settings.netshield.full; };
        };

        killSwitch = mkBoolOption { default = settings.killSwitch; };
        portForwarding = mkBoolOption { default = settings.portForwarding; };
        customDns = mkBoolOption { default = settings.customDns; };
        customDnsServers = mkStrOption { default = settings.customDnsServers; };
        vpnAccelerator = mkBoolOption { default = settings.vpnAccelerator; };
        moderateNat = mkBoolOption { default = settings.moderateNat; };
        ipv6 = mkBoolOption { default = settings.ipv6; };
        anonymousCrashReports = mkBoolOption { default = settings.anonymousCrashReports; };
      };
    };

  outputs.nixosModules =
    { ... }:
    [
      (
        {
          config,
          lib,
          pkgs,
          ...
        }:
        let
          inherit (config) icedos;

          inherit (icedos.applications.protonvpn-cli)
            connect
            desktop-entry
            plaintextKeyring
            settings
            ;

          inherit (icedos.applications.protonvpn-cli.kde) tray;

          inherit (icedosLib) validate;

          widget =
            icedos.applications.protonvpn-cli.kde.widget && config.services.desktopManager.plasma6.enable;

          inherit (lib)
            concatStringsSep
            escapeShellArg
            mkIf
            optional
            ;

          sessionTargets = icedosLib.desktopSessionTargets config;

          # Force proton.loader's json backend so nothing probes the Secret Service, and
          # outrank vpn-rotate's plain proton-vpn-cli, which would otherwise win the profile.
          protonvpnCli =
            if plaintextKeyring then
              lib.setPrio 1 (
                pkgs.symlinkJoin {
                  name = "proton-vpn-cli-plaintext-keyring";
                  paths = [ pkgs.proton-vpn-cli ];
                  nativeBuildInputs = [ pkgs.makeWrapper ];
                  postBuild = ''
                    mv $out/bin/protonvpn $out/bin/protonvpn.real
                    makeWrapper $out/bin/protonvpn.real $out/bin/protonvpn \
                      --set PROTON_LOADER_OVERRIDES "keyring=json"
                  '';
                }
              )
            else
              pkgs.proton-vpn-cli;

          onOff = b: if b then "on" else "off";

          netshieldValue =
            if settings.netshield.full then
              "malware-ads-trackers"
            else if settings.netshield.malware then
              "malware-only"
            else
              "off";

          killSwitchValue = if settings.killSwitch then "standard" else "off";

          customDnsValid = validate.requires {
            when = settings.customDns;
            require = settings.customDnsServers != "";
            path = "icedos.applications.protonvpn-cli.settings.customDnsServers";
            msg = "must be non-empty when customDns is true";
          };

          connectArgs = concatStringsSep " " (
            optional (connect.country != "") "--country ${escapeShellArg connect.country}"
            ++ optional (connect.city != "") "--city ${escapeShellArg connect.city}"
            ++ optional connect.p2p "--p2p"
            ++ optional connect.securecore "-sc"
            ++ optional connect.tor "--tor"
            ++ optional connect.random "--random"
          );

          customDnsLine =
            if (customDnsValid && settings.customDns) then
              "protonvpn config set custom-dns on --dns ${escapeShellArg settings.customDnsServers}"
            else
              "protonvpn config set custom-dns off";

          startScript = ''
            ${icedosLib.bash.exportSystemPath}

            flag_dir="$XDG_RUNTIME_DIR/protonvpn-cli"
            flag="$flag_dir/connected"

            # Fresh-session gate: flag lives in $XDG_RUNTIME_DIR which logind
            # wipes on full session teardown (logout / reboot). Any other
            # invocation (systemctl restart, rebuild-triggered restart) finds
            # the flag and exits early, preserving the user's runtime state.
            if [ -e "$flag" ]; then
              exit 0
            fi

            mkdir -p "$flag_dir"

            protonvpn config set netshield ${netshieldValue}
            protonvpn config set kill-switch ${killSwitchValue}
            protonvpn config set port-forwarding ${onOff settings.portForwarding}
            protonvpn config set vpn-accelerator ${onOff settings.vpnAccelerator}
            protonvpn config set moderate-nat ${onOff settings.moderateNat}
            protonvpn config set ipv6 ${onOff settings.ipv6}
            protonvpn config set anonymous-crash-reports ${onOff settings.anonymousCrashReports}
            ${customDnsLine}

            protonvpn connect ${connectArgs}

            touch "$flag"
          '';

          launcherScript = ''
            ${icedosLib.bash.exportSystemPath}

            PVPN="${protonvpnCli}/bin/protonvpn"
            ZEN="${pkgs.zenity}/bin/zenity"

            action=$("$ZEN" --list --title="ProtonVPN" --column="Action" \
              Connect Disconnect Status) || exit 0

            case "$action" in
              Connect)
                country=$("$ZEN" --list --title="ProtonVPN — Country" \
                  --column="Country" \
                  Default ${concatStringsSep " " (map escapeShellArg desktop-entry.countries)} "Other…") || exit 0
                if [ "$country" = "Other…" ]; then
                  country=$("$ZEN" --entry --title="ProtonVPN — Country" \
                    --text="ISO country code (e.g. US, GB):") || exit 0
                fi
                if [ "$country" = "Default" ] || [ -z "$country" ]; then
                  out=$("$PVPN" connect 2>&1) || rc=$?
                else
                  out=$("$PVPN" connect --country "$country" 2>&1) || rc=$?
                fi
                if [ -n "''${rc:-}" ]; then
                  "$ZEN" --error --title="ProtonVPN" --text="$out"
                else
                  "$ZEN" --info --title="ProtonVPN" --text="$out"
                fi
                ;;
              Disconnect)
                out=$("$PVPN" disconnect 2>&1) || rc=$?
                if [ -n "''${rc:-}" ]; then
                  "$ZEN" --error --title="ProtonVPN" --text="$out"
                else
                  "$ZEN" --info --title="ProtonVPN" --text="$out"
                fi
                ;;
              Status)
                "$PVPN" status 2>&1 | "$ZEN" --text-info \
                  --title="ProtonVPN — Status" --width=520 --height=360
                ;;
            esac
          '';

          launcherBin = pkgs.writeShellScriptBin "protonvpn-launcher" launcherScript;

          protonvpnPlasmoid = pkgs.stdenvNoCC.mkDerivation {
            pname = "protonvpn-plasmoid";
            version = "0.1.0";
            src = ./plasmoid;
            dontConfigure = true;
            dontBuild = true;
            installPhase = ''
              runHook preInstall
              dst="$out/share/plasma/plasmoids/org.icedos.protonvpn"
              mkdir -p "$dst"
              cp -r ./* "$dst/"
              substituteInPlace "$dst/metadata.json" \
                --replace-fail '@tray@' ${lib.boolToString tray}
              substituteInPlace "$dst/contents/ui/main.qml" \
                --replace-fail '@protonvpn@' '${protonvpnCli}/bin/protonvpn' \
                --replace-fail '@favorites@' ${escapeShellArg (builtins.toJSON desktop-entry.countries)}
              runHook postInstall
            '';
            meta.description = "ProtonVPN KDE Plasma 6 widget";
          };
        in
        {
          home-manager.sharedModules = [
            {
              # Add via "Add Widgets", or pin "org.icedos.protonvpn" in icedos.desktop.kde.panel.widgets.
              home.packages = optional widget protonvpnPlasmoid;

              systemd.user.services.protonvpn-cli = {
                Unit = {
                  Description = "Proton VPN CLI";
                  After = [ "graphical-session.target" ] ++ sessionTargets;
                  PartOf = "graphical-session.target";
                  StartLimitIntervalSec = 60;
                  StartLimitBurst = 60;
                };

                Install.WantedBy = sessionTargets;

                Service = {
                  Type = "oneshot";
                  RemainAfterExit = true;
                  ExecStart = "${pkgs.writeShellScriptBin "protonvpn-cli-start" startScript}/bin/protonvpn-cli-start";
                  Nice = "-20";
                  Restart = "on-failure";
                };
              };

              xdg.desktopEntries.protonvpn = mkIf desktop-entry.enable {
                name = "ProtonVPN Controller";
                genericName = "Connect, disconnect, or check ProtonVPN status";
                icon = "protonvpn";
                exec = "${launcherBin}/bin/protonvpn-launcher";
                terminal = false;
                type = "Application";

                categories = [
                  "Network"
                  "Security"
                ];

                settings.Keywords = "vpn;proton;privacy;";
              };
            }
          ];

          environment.systemPackages = with pkgs; [
            protonvpnCli
            zenity
          ];

          icedos.system.tips.list =
            lib.optionals settings.killSwitch [
              "The VPN kill switch is on, so nothing leaks if the tunnel drops."
            ]
            ++ lib.optionals desktop-entry.enable [
              "ProtonVPN controller entry is in your app menu."
            ]
            ++ lib.optionals widget [
              (
                if tray then
                  "ProtonVPN sits in the Plasma system tray. You can also add it to a panel as a widget."
                else
                  "Add the ProtonVPN widget to a Plasma panel, or turn it on in the system tray settings."
              )
            ];
        }
      )
    ];

  meta = {
    name = "protonvpn-cli";
  };
}
