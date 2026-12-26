import { Dialog } from "./Dialog";

export interface Decision {
  title: string;
  detail: string;
  action: string;
  cancel?: string;
  approve: () => void;
}

export function DecisionDialog({ decision, onClose }: { decision: Decision; onClose: () => void }) {
  return (
    <Dialog variant="modal" label={decision.title} onDismiss={onClose} closeOnBackdrop={false}>
      <div className="decision-body">
        <h2>{decision.title}</h2>
        <p>{decision.detail}</p>
        <div className="decision-choices">
          <button type="button" className="btn" data-dialog-focus onClick={onClose}>
            {decision.cancel || "取消"}
          </button>
          <button
            type="button"
            className="btn btn-danger-solid"
            onClick={() => {
              onClose();
              decision.approve();
            }}
          >
            {decision.action}
          </button>
        </div>
      </div>
    </Dialog>
  );
}
