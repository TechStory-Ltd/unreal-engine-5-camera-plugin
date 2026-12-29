# Camera Motion Link for Unreal Engine 5

Drive an Unreal Engine Cine Camera live from your phone with the **[Camera Motion Studio](https://play.google.com/store/apps/details?id=com.techstory.livetracker)** Android app.

![Camera Motion Link: an Unreal viewport, the OpenTrackIO source in Live Link and the phone app](images/overview.png)

The plugin adds a dockable editor panel for creating a camera rig, checking the Live Link connection, and managing scene markers. Live Link OpenTrackIO (Unreal Engine 5.6 or newer) or Live Link FreeD carries camera position, rotation, and lens data; choose one in the plugin's **Settings** tab. OSC lets you control Sequencer and Take Recorder from the phone and send Unreal actors back to the app as markers.

- Unreal Engine 5 editor. OpenTrackIO needs 5.6 or newer (its Live Link plugin is Beta); FreeD works on older versions. Plugin startup and simulated connections were tested in UE 5.5 and 5.8, and the dockable panel was exercised in UE 5.5.
- Camera Motion Studio on an Android phone connected to the same local network as the Unreal workstation.
- Content-only plugin with Python scripts. No C++ build is required.

![The Camera Motion Link Setup tab showing Live Link, camera rig, OSC listener and phone settings](images/setup.png)

## Contents

- [Install](#install)
- [Connect the phone](#connect-the-phone)
- [Control Sequencer and record a take](#control-sequencer-and-record-a-take)
- [Send scene markers to the phone](#send-scene-markers-to-the-phone)
- [Panel settings](#panel-settings)
- [If nothing arrives](#if-nothing-arrives)
- [License](#license)

## Install

1. Download this repository with **Code > Download ZIP** and extract it.
2. Copy the extracted `CameraMotionLink` folder into your Unreal project's `Plugins` folder. Create `Plugins` if needed. The resulting path should be `YourProject/Plugins/CameraMotionLink/CameraMotionLink.uplugin`.
3. Open or restart the Unreal Editor. Check that **Camera Motion Link** is enabled under **Edit > Plugins**. Unreal turns on the plugins it needs with it: Python Editor Script Plugin, Live Link, Live Link Camera, and Live Link FreeD.

   For **OpenTrackIO** (Unreal Engine 5.6 or newer), also enable **Live Link OpenTrackIO** yourself under **Edit > Plugins** and restart the editor.

   ![Camera Motion Link enabled in the Unreal Plugins browser](images/plugins.png)

4. Open a level and choose **Window > Camera Motion Link**.

   <img src="images/main_menu.png" alt="Camera Motion Link in the Unreal Editor Window menu" width="320">

## Connect the phone

1. In Unreal, open **Window > Virtual Production > Live Link** and add the source that matches the **Live Link source** chosen in the plugin's **Settings** tab (default FreeD).
   - **OpenTrackIO** (5.6+): choose **+ Source > OpenTrackIO Source**. For **Unicast**, set the **Unicast Port** to the plugin's source port (default **55555**). For **Multicast**, set the **Multicast Group** to `239.135.1.<Camera ID>`. Set **Subject Name** to `Camera <Camera ID>` (for example `Camera 1`); with **Auto** the subject gets another name and the rig does not follow it.
   - **FreeD**: choose **+ Source > LiveLinkFreeD Source**, enter `0.0.0.0` as the listen address, and use the FreeD port shown in the **Setup** tab. The default is **40000**. The screenshots show a project that uses port **4000**.
   ![The Live Link window with the OpenTrackIO source and its Camera Motion Studio subject receiving, next to the Unreal viewport](images/live-link-opentrackio.png)

   This source was added with **Subject Name** on Auto, so its subject is named after the app. For the plugin's camera rig, set it to `Camera <Camera ID>`.

2. In **Camera Motion Link > Setup**, click **Create Camera Rig**. This adds an origin and a Cine Camera for the selected Camera ID. The rig enables **Use Camera Range** on its Live Link camera controller. Move the rig's origin to place the start of the shot, then save the level.
3. In Camera Motion Studio, open **Settings > Stream** and match these values. **Copy Values** in the plugin's Setup tab copies the Unreal-side connection details.

   | Phone setting | Value |
   | --- | --- |
   | **Protocol** | OpenTrackIO or FreeD, as chosen in the plugin |
   | **Target IP** | The Unreal workstation's local network address. For OpenTrackIO multicast, set **Send mode** to Multicast and use `239.135.1.<Camera ID>` |
   | **Port** | Match the Unreal source and plugin settings. Default **55555** for OpenTrackIO, **40000** for FreeD |
   | **Camera ID** | Match the plugin. Default **1** (OpenTrackIO allows 1 to 200) |
   | **OSC port** | Match the plugin's OSC command port. Default **8000** |

4. Tap **Start Stream** on the phone. Look for the subject in the Live Link window and pilot the Cine Camera in the Unreal viewport. Move the phone and verify the camera follows. Calibrate zoom, focus, and iris in the app's lens settings before using those controls for a shot.

![The phone in Fly mode, showing the Unreal picture returned by Pixel Streaming, with the live pose readout](images/phone-fly.png)

The Unreal picture on the phone is optional. It needs Unreal's Pixel Streaming server and the app's **UE** viewfinder mode.

To restore the Live Link source when the project opens, save it from **Live Link > Presets** and assign it under **Project Settings > Plugins > Live Link > Default Live Link Preset**.

## Control Sequencer and record a take

Use the app's Pro **OSC buttons** while the plugin's command listener is running. Camera tracking (OpenTrackIO or FreeD) and OSC commands use separate ports.

| Command | In Unreal |
| --- | --- |
| `play` | Play the open Level Sequence |
| `stop` | Pause Sequencer and stop an active recording |
| `record` | Start Take Recorder |
| `goto_start` / `goto_end` | Jump to the start or end of the playback range |
| `step_forward` / `step_back` | Move one frame forward or back |

Open the Level Sequence before sending playback commands. For recording, enable Unreal's **Take Recorder** plugin and add the Cine Camera as a recording source in Take Recorder before sending `record`.

## Send scene markers to the phone

1. On the phone, turn on **Settings > Stream > Scene link > Accept a marker link**.
2. In the plugin's **Settings** tab, enter the phone's IP address and marker link port, then click **Apply Settings**. The default marker link port is **4001**.
3. Select actors in the Unreal viewport or Outliner. Open **Markers** and click **Add Selected Actors**.
4. Tap **Allow** on the phone when prompted, then open the app's **Scene** tab.

![The Markers tab with a selected actor, marker properties, and role controls](images/markers.png)

On the phone, the actor appears on the **Scene** tab with its distance and the **Focus**, **Aim** and **Ref** roles. The **Lens** tab drives zoom, focus and iris.

<img src="images/phone-scene-lens.png" alt="The app's Scene tab listing an Unreal actor as a marker, and its Lens tab with zoom, focus and iris controls" width="640">

Select a marker to set its shape, colour, anchor, and size. Leave the size fields blank to use actor bounds. You can assign **Focus** to hold focus on the actor, **Aim** to point the camera toward it, or **Reference** to move the phone's camera with it. **Send Roles to Phone** reapplies the assignments from Unreal. Save the level to keep the marker settings.

## Panel settings

![The Settings tab showing the Live Link source, OSC, Camera ID, marker destination, and diagnostics](images/settings.png)

- **Setup** shows the Live Link source, camera rig, and OSC listener state. Use it to create or bind the rig and start or stop the listener.
- **Markers** adds and removes scene markers and edits their properties and roles. You can send up to 16 markers.
- **Settings** manages the Live Link source (FreeD or OpenTrackIO), its UDP port, OpenTrackIO multicast, Camera ID, OSC command port, listener auto-start, and marker destination. **Diagnostics** shows command activity. Project connection settings are stored in `Saved/LiveTracker/settings.json`.

## If nothing arrives

- **No OpenTrackIO or FreeD subject**. Check that the phone and computer are on the same network, the phone is streaming to the workstation's IP address, and the ports match in the app, the plugin, and Live Link (OpenTrackIO: UDP 55555 unless you changed it, and the source's **Subject Name** is `Camera <Camera ID>`, not Auto). Allow Unreal to receive UDP on the local network through the firewall.
- **Subject visible but the camera does not move**. Match the Camera ID in the app and plugin, then use **Bind Camera Rig** if the existing rig needs to follow a different subject.
- **Phone buttons do nothing**. Check that the OSC listener is running, the OSC ports match, and the phone is sending the same Camera ID. Look in **Settings > Diagnostics** for incoming commands.
- **No markers on the phone**. Check that **Accept a marker link** is enabled, the phone's current IP and marker port match the plugin, and you accepted the link prompt.

Camera Motion Link runs in the Unreal Editor. Its Python tools are intended for editor workflows.

## License

Camera Motion Link is licensed under the MIT License. See [LICENSE](LICENSE).

Copyright © 2026 TechStory Ltd.
