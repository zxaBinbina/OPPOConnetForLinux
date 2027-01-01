//! Desktop stream profiles. Only the encoded stream is scaled, never the Portal
//! stream's coordinate system or the user's display mode.
use anyhow::{anyhow, ensure, Context, Result};
use gstreamer as gst;
use gstreamer::prelude::*;
use serde_json::Value;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Codec {
    H264,
    H265,
    Vp8,
    Vp9,
}

impl Codec {
    pub fn name(self) -> &'static str {
        match self {
            Self::H264 => "h264",
            Self::H265 => "h265",
            Self::Vp8 => "vp8",
            Self::Vp9 => "vp9",
        }
    }

    pub fn set_bitrate(self, encoder: &gst::Element, kbps: u32) {
        match self {
            Self::H264 | Self::H265 => encoder.set_property("bitrate", kbps),
            Self::Vp8 | Self::Vp9 => encoder.set_property("target-bitrate", (kbps * 1000) as i32),
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) struct Profile {
    pub codec: Codec,
    pub fps: u32,
    pub limit: (u32, u32),
    pub monochrome: bool,
}

impl Profile {
    pub fn initial(fps: u32) -> Self {
        Self {
            codec: Codec::H264,
            fps,
            limit: (1600, 1600),
            monochrome: false,
        }
    }

    pub fn requested(value: &Value) -> Result<Self> {
        let integer = |key: &str, min, max| -> Result<u32> {
            let number = value[key]
                .as_u64()
                .context("invalid video profile integer")?;
            ensure!(
                (min..=max).contains(&number),
                "video profile outside limits"
            );
            Ok(number as u32)
        };
        let codec = match value["codec"].as_str() {
            Some("h264") => Codec::H264,
            Some("h265") => Codec::H265,
            Some("vp8") => Codec::Vp8,
            Some("vp9") => Codec::Vp9,
            _ => return Err(anyhow!("unsupported video codec")),
        };
        let monochrome = value["monochrome"]
            .as_bool()
            .context("invalid video color mode")?;
        let limit = (
            integer("max_width", 64, 3840)?,
            integer("max_height", 64, 2160)?,
        );
        ensure!(limit.0 >= limit.1, "video limit must be in landscape order");
        Ok(Self {
            codec,
            fps: integer("fps", 1, 60)?,
            limit,
            monochrome,
        })
    }

    pub fn fallback(self) -> Self {
        Self {
            limit: (self.limit.0.min(1600), self.limit.1.min(1600)),
            ..Self::initial(self.fps.min(30))
        }
    }

    pub fn available(self) -> bool {
        let factories: &[&str] = match self.codec {
            Codec::H264 => &["x264enc", "h264parse"],
            Codec::H265 => &["x265enc", "h265parse"],
            Codec::Vp8 => &["vp8enc"],
            Codec::Vp9 => &["vp9enc"],
        };
        factories
            .iter()
            .all(|name| gst::ElementFactory::find(name).is_some())
            && (!self.monochrome || gst::ElementFactory::find("videobalance").is_some())
    }

    pub fn size(self, width: u32, height: u32) -> (u32, u32) {
        let (x, y) = if width < height {
            (self.limit.1, self.limit.0)
        } else {
            self.limit
        };
        let scale = (f64::from(x) / f64::from(width.max(2)))
            .min(f64::from(y) / f64::from(height.max(2)))
            .min(1.0);
        let scaled = |length| ((f64::from(length) * scale) as u32 & !1).max(2);
        (scaled(width), scaled(height))
    }

    pub fn chain(self, width: u32, height: u32, bitrate: u32) -> String {
        let fps = self.fps;
        let encoder = match self.codec {
            Codec::H264 => format!(
                "x264enc name=remote_encoder tune=zerolatency speed-preset=ultrafast bitrate={bitrate} key-int-max={fps} ! \
                 h264parse config-interval=-1 ! video/x-h264,stream-format=byte-stream,alignment=au"),
            Codec::H265 => format!(
                "x265enc name=remote_encoder tune=zerolatency speed-preset=ultrafast bitrate={bitrate} key-int-max={fps} \
                 option-string=pools=4:frame-threads=1 ! h265parse config-interval=-1 ! \
                 video/x-h265,stream-format=byte-stream,alignment=au"),
            Codec::Vp8 | Codec::Vp9 => format!(
                "{}enc name=remote_encoder cpu-used=8 deadline=1 lag-in-frames=0 threads=4 \
                 end-usage=cbr keyframe-max-dist={fps} target-bitrate={}", self.codec.name(), bitrate * 1000),
        };
        // I400 requests use neutral chroma in a portable I420 bitstream.
        let color = if self.monochrome {
            "videobalance saturation=0.0 ! "
        } else {
            ""
        };
        format!(
            "queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! \
             videoconvert ! videoscale ! videorate drop-only=true max-rate={fps} ! \
             video/x-raw,format=I420,width={width},height={height},framerate=(fraction)[0/1,{fps}/1] ! \
             {color}{encoder}"
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn video_profile_bounds_are_checked_before_pipeline_creation() {
        let request =
            json!({"codec":"vp9","fps":60,"max_width":3840,"max_height":2160,"monochrome":true});
        let profile = Profile::requested(&request).unwrap();
        assert_eq!(profile.size(4096, 3072), (2880, 2160));
        assert_eq!(profile.size(3072, 4096), (2160, 2880));
        assert_eq!(profile.size(855, 483), (854, 482));
        assert_eq!(profile.fallback(), Profile::initial(30));
        for (key, bad) in [
            ("codec", json!("vp8 ! filesink")),
            ("codec", json!("av1")),
            ("fps", json!(true)),
            ("fps", json!(61)),
            ("fps", json!(0)),
            ("max_width", json!(3841)),
            ("max_height", json!(0)),
            ("max_width", json!(1280)),
            ("monochrome", json!(1)),
        ] {
            let mut invalid = request.clone();
            invalid[key] = bad;
            assert!(Profile::requested(&invalid).is_err());
        }
    }

    #[test]
    fn video_profile_fallback_respects_small_or_slow_controller() {
        let profile = Profile {
            codec: Codec::Vp8,
            fps: 10,
            limit: (640, 480),
            monochrome: true,
        };
        let fallback = profile.fallback();
        assert_eq!(fallback.fps, 10);
        assert_eq!(fallback.codec, Codec::H264);
        assert_eq!(fallback.size(1920, 1080), (640, 360));
        assert_eq!(fallback.size(1200, 1800), (426, 640));
        assert_eq!(fallback.fallback(), fallback);
    }

    #[test]
    fn available_profiles_encode_decode_and_change_bitrate_with_real_gstreamer() -> Result<()> {
        gst::init()?;
        for codec in [Codec::H264, Codec::H265, Codec::Vp8, Codec::Vp9] {
            let profile = Profile {
                codec,
                monochrome: codec == Codec::Vp8,
                ..Profile::initial(15)
            };
            let decoder = format!("avdec_{}", codec.name());
            if !profile.available() || gst::ElementFactory::find(&decoder).is_none() {
                ensure!(codec != Codec::H264, "baseline desktop codec unavailable");
                continue;
            }
            let chain = profile.chain(320, 180, 1500);
            let pipeline = gst::parse::launch(&format!(
                "videotestsrc is-live=true num-buffers=12 pattern=red ! \
                 video/x-raw,width=640,height=360,framerate=30/1 ! {chain} ! \
                 {decoder} max-threads=1 ! videoconvert ! video/x-raw,format=I420 ! \
                 appsink name=decoded sync=false max-buffers=1 drop=false"
            ))?
            .downcast::<gst::Pipeline>()
            .unwrap();
            let encoder = pipeline.by_name("remote_encoder").unwrap();
            let sink = pipeline
                .by_name("decoded")
                .unwrap()
                .downcast::<gstreamer_app::AppSink>()
                .unwrap();
            let result = (|| -> Result<usize> {
                pipeline.set_state(gst::State::Playing)?;
                let mut count = 0;
                while let Some(sample) = sink.try_pull_sample(gst::ClockTime::from_seconds(3)) {
                    count += 1;
                    let data = sample.buffer().unwrap().map_readable()?;
                    ensure!(data.size() == 320 * 180 * 3 / 2, "incorrect scaled size");
                    let neutral = data.as_slice()[320 * 180..]
                        .iter()
                        .all(|&value| value.abs_diff(128) <= 2);
                    ensure!(neutral == profile.monochrome, "wrong chroma for {codec:?}");
                    if count == 1 {
                        codec.set_bitrate(&encoder, 2400);
                    }
                }
                ensure!(sink.is_eos(), "decode timed out");
                Ok(count)
            })();
            let _ = pipeline.set_state(gst::State::Null);
            let count = result.with_context(|| format!("round trip failed for {codec:?}"))?;
            ensure!(
                (2..=7).contains(&count),
                "frame cap failed for {codec:?}: {count}"
            );
        }
        Ok(())
    }
}
