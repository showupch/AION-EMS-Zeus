# AION EMS Zeus — Marketplace Setup

AION EMS Zeus is available in the Home Assistant Marketplace. Make sure Marketplace is installed and available in your Home Assistant instance before installing Zeus.

## Install from Marketplace

1. Open **Marketplace** in Home Assistant.
2. Search for **AION EMS Zeus**.
3. Open the integration and install it.
4. Restart Home Assistant.
5. Go to **Settings → Devices & services → Add integration**.
6. Search for **AION EMS Zeus** and complete the configuration flow.

[Open AION EMS Zeus in Marketplace](https://my.home-assistant.io/redirect/hacs_repository/?repository=AION-EMS-Zeus&category=Integration&owner=showupch)

## Add a custom repository if needed

If Zeus does not appear in Marketplace, open its menu and choose **Custom repositories**.

- Repository: `https://github.com/showupch/AION-EMS-Zeus`
- Category: **Integration**

Add the repository, then search for AION EMS Zeus again and follow the installation steps above.

## Updating Zeus

Back up Home Assistant, open **Marketplace**, update AION EMS Zeus to the latest stable release, restart Home Assistant and verify your existing configuration.

See the [latest stable release](https://github.com/showupch/AION-EMS-Zeus/releases/latest) for packages and release notes.

## Frontend

The integration includes its frontend module inside:

`custom_components/aion_ems_zeus/frontend/`

Zeus serves the bundled frontend through its Home Assistant integration endpoint. The root `www/aion_ems_zeus/` mirror is retained for compatible manual installations.

## Repository validation

The technical files required by the Marketplace provider and release validation remain in the repository:

- `hacs.json`
- `.github/workflows/validate.yaml`
- `.github/workflows/hassfest.yaml`
- `brand/icon.png`
- `custom_components/aion_ems_zeus/manifest.json`

For release installation, use the uploaded `aion_ems_zeus.zip` asset, not GitHub's automatically generated source archives.
