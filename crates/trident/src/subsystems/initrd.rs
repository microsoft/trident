use log::{debug, info};

use osutils::mkinitrd;
use trident_api::{
    constants::internal_params::DRACUT_DEBUG,
    error::{ReportError, ServicingError, TridentError},
};

use crate::engine::{storage, EngineContext, Subsystem};

#[derive(Default)]
pub struct InitrdSubsystem;
impl Subsystem for InitrdSubsystem {
    fn name(&self) -> &'static str {
        "initrd"
    }

    fn writable_etc_overlay(&self) -> bool {
        false
    }

    #[tracing::instrument(name = "initrd_regeneration", skip_all)]
    fn configure(&mut self, ctx: &EngineContext) -> Result<(), TridentError> {
        if ctx.is_uki()? {
            debug!("Skipping initrd regeneration because UKI is in use");
            return Ok(());
        }
        if ctx.is_stream_image {
            debug!("Skipping initrd regeneration during stream-image");
            return Ok(());
        }

        // We could autodetect configurations on the fly, but for more predictable
        // behavior and speedier subsequent boots, we will regenerate the host-specific initrd
        // here.

        // At the moment, this is needed for RAID, encryption, adding a root
        // password into initrd and to update the hardcoded UUID of the ESP.

        storage::reconcile_uuid_aliases(ctx).structured(ServicingError::ReconcileUuidAliases)?;

        info!("Regenerating initrd");
        mkinitrd::execute(ctx.spec.internal_params.get_flag(DRACUT_DEBUG))
    }
}
