import { notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
import type { PaymentBooking } from './api';

/**
 * Say what undoing a payment did to the income it had booked. A booking left
 * in the ledger needs correcting by hand, so that notice stays until dismissed.
 */
export function announceBooking(booking: PaymentBooking | undefined): void {
  if (booking?.status === 'removed') {
    notifySuccess(booking.message, { key: 'money:booking' });
  } else if (booking?.status === 'kept' || booking?.status === 'unknown') {
    notifyWarning(booking.message, { key: 'money:booking', duration: 0 });
  }
}
