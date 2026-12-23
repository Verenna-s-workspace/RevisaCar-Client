import axios, { AxiosError } from 'axios';
import type {
  CustomerSession, CustomerProfile, Vehicle, VehicleFormData,
  Appointment, Estimate, ServiceHistory, Notification,
  MaintenanceReminder, DashboardSummary, AuthTokens,
  VehicleHealth, VehicleQRLink, VehicleDocument, InspectionReport,
  OficinaVinculada, ResultadoConvite,
} from '../types';

const BASE_URL = import.meta.env.VITE_API_URL || 'http://localhost:8001/api';

// Os dados de mock do modo dev/showcase (VITE_BYPASS_LOGIN=true) não moram mais
// aqui: são servidos pela camada MSW (src/mocks) interceptando na rede. Esta
// camada voltou a ser puro cliente HTTP.

export const apiClient = axios.create({
  baseURL: BASE_URL,
  headers: { 'Content-Type': 'application/json' },
  timeout: 10_000,
  // Envia/recebe o cookie httpOnly do refresh token (o JS nunca o lê — anti-XSS).
  withCredentials: true,
});

// ── Attach JWT to every request ───────────────────────────────────────────────
apiClient.interceptors.request.use((config) => {
  const raw = localStorage.getItem('customer_session');
  if (raw) {
    try {
      const session: CustomerSession = JSON.parse(raw);
      if (session.access) config.headers.Authorization = `Bearer ${session.access}`;
    } catch { /* ignore */ }
  }
  return config;
});

// ── Auto-refresh on 401 ───────────────────────────────────────────────────────
let refreshing = false;
apiClient.interceptors.response.use(
  (r) => r,
  async (error: AxiosError) => {
    const orig = error.config as any;
    if (error.response?.status === 401 && !orig._retry && !refreshing) {
        orig._retry = true;
        refreshing = true;
        try {
          const raw = localStorage.getItem('customer_session');
          if (raw) {
            const session: CustomerSession = JSON.parse(raw);
            // O refresh token vem do cookie httpOnly (withCredentials). O corpo
            // segue apenas como fallback para sessões antigas ainda no localStorage.
            const { data } = await axios.post(
              `${BASE_URL}/customer/auth/refresh`,
              session.refresh ? { refresh: session.refresh } : {},
              { withCredentials: true },
            );
            session.access = data.access;
            localStorage.setItem('customer_session', JSON.stringify(session));
            orig.headers.Authorization = `Bearer ${data.access}`;
            return apiClient(orig);
          }
        } catch {
          localStorage.removeItem('customer_session');
          window.location.href = '/';
        } finally {
          refreshing = false;
        }
    }

    // Trava de pré-cadastro: a conta entrou com PIN e ainda não completou o
    // registro; o backend devolve 403 em qualquer rota além das de finalizar.
    // Marca a sessão como incompleta (cobre sessões antigas, sem a flag) e
    // devolve o cliente para a tela de completar cadastro.
    if (error.response?.status === 403
        && (error.response.data as any)?.code === 'registration_required') {
      try {
        const raw = localStorage.getItem('customer_session');
        if (raw) {
          const session: CustomerSession = JSON.parse(raw);
          session.registration_complete = false;
          localStorage.setItem('customer_session', JSON.stringify(session));
        }
        // zustand persist ('revisacar-auth'): atualiza também para o guard do
        // React Router travar a conta já no próximo render/reload.
        const rawStore = localStorage.getItem('revisacar-auth');
        if (rawStore) {
          const persisted = JSON.parse(rawStore);
          if (persisted?.state?.session) {
            persisted.state.session.registration_complete = false;
            localStorage.setItem('revisacar-auth', JSON.stringify(persisted));
          }
        }
      } catch { /* ignore */ }
      if (!window.location.pathname.startsWith('/completar-cadastro')) {
        window.location.href = '/completar-cadastro';
      }
    }
    return Promise.reject(error);
  }
);

// ── Auth ──────────────────────────────────────────────────────────────────────

export const authApi = {
  register: (data: { name: string; email: string; phone: string; password: string; password_confirm: string }) =>
    apiClient.post<AuthTokens & { customer: { id: string; name: string; email: string } }>('/customer/auth/register', data),

  login: (email: string, password: string) =>
    apiClient.post<AuthTokens & { customer: { id: string; name: string; email: string } }>('/customer/auth/login', { email, password }),

  // Login com PIN de pré-cadastro (a oficina deu um PIN de 6 dígitos no balcão).
  pinLogin: (documento: string, pincode: string) =>
    apiClient.post<AuthTokens & {
      customer: { id: string; name: string; email: string | null; email_verified: boolean };
      precadastro: boolean;
      completar_cadastro: boolean;
    }>('/customer/auth/pin-login', { documento, pincode }),

  // Finaliza o cadastro de quem entrou com PIN: escolhe a senha (+ e-mail/telefone).
  completeRegistration: (data: { password: string; password_confirm: string; email?: string; phone?: string }) =>
    apiClient.post<{ detail: string }>('/customer/me/complete', data),

  forgotPassword: (email: string) =>
    apiClient.post('/customer/auth/forgot-password', { email }),

  resetPassword: (token: string, new_password: string, new_password_confirm: string) =>
    apiClient.post('/customer/auth/reset-password', { token, new_password, new_password_confirm }),

  verifyEmail: (token: string) =>
    apiClient.post('/customer/auth/verify-email', { token }),

  resendVerification: (email: string) =>
    apiClient.post('/customer/auth/resend-verification', { email }),

  logout: () =>
    apiClient.post('/customer/auth/logout').catch(() => { /* limpar cookie é best-effort */ }),

  // Exclui a conta do cliente autenticado (e todos os dados relacionados).
  deleteAccount: () => apiClient.delete<{ detail: string }>('/customer/me'),
};

// ── Profile ───────────────────────────────────────────────────────────────────

export const profileApi = {
  get: () => apiClient.get<CustomerProfile>('/customer/me'),
  update: (data: Partial<CustomerProfile>) => apiClient.patch<CustomerProfile>('/customer/me', data),
  changePassword: (data: { old_password: string; new_password: string; new_password_confirm: string }) =>
    apiClient.post('/customer/me/change-password', data),
};

// ── Dashboard ─────────────────────────────────────────────────────────────────

export const dashboardApi = {
  get: () => apiClient.get<DashboardSummary>('/customer/dashboard'),
};

// ── Vehicles ──────────────────────────────────────────────────────────────────

export interface PlateLookupResult {
  available: boolean;
  found: boolean;
  vehicle: (Partial<VehicleFormData> & { plate: string }) | null;
}

export const plateApi = {
  // Consulta de placa (provedor externo). Envelope: {available, found, vehicle}.
  lookup: (plate: string) => apiClient.get<PlateLookupResult>('/customer/plate-lookup', { params: { plate } }),
};

export const vehiclesApi = {
  list: () => apiClient.get<Vehicle[]>('/customer/vehicles'),
  get: (id: string) => apiClient.get<Vehicle>(`/customer/vehicles/${id}`),
  create: (data: VehicleFormData) => apiClient.post<Vehicle>('/customer/vehicles', data),
  update: (id: string, data: Partial<VehicleFormData>) => apiClient.patch<Vehicle>(`/customer/vehicles/${id}`, data),
  delete: (id: string) => apiClient.delete(`/customer/vehicles/${id}`),
};

// ── Appointments ──────────────────────────────────────────────────────────────

export const appointmentsApi = {
  list: (statusFilter?: string) =>
    apiClient.get<Appointment[]>('/customer/appointments', { params: statusFilter ? { status: statusFilter } : {} }),
  get: (id: string) => apiClient.get<Appointment>(`/customer/appointments/${id}`),
  create: (data: {
    vehicle_id: string; service_type: string; service_description?: string;
    date: string; time_slot: string; notes?: string;
  }) => apiClient.post<Appointment>('/customer/appointments', data),
  cancel: (id: string) => apiClient.delete(`/customer/appointments/${id}`),
};

// ── Availability ──────────────────────────────────────────────────────────────

export const availabilityApi = {
  getDays: (year: number, month: number) =>
    apiClient.get<{ year: number; month: number; available_dates: string[] }>('/customer/availability', { params: { year, month } }),
  getTimes: (date: string) =>
    apiClient.get<{ date: string; times: string[] }>('/customer/availability/times', { params: { date } }),
};

// ── Estimates ─────────────────────────────────────────────────────────────────

export const estimatesApi = {
  list: (statusFilter?: string) =>
    apiClient.get<Estimate[]>('/customer/estimates', { params: statusFilter ? { status: statusFilter } : {} }),
  get: (id: string) => apiClient.get<Estimate>(`/customer/estimates/${id}`),
  approve: (id: string, comment?: string) => apiClient.post(`/customer/estimates/${id}`, { action: 'aprovar', comment }),
  reject: (id: string, comment?: string) => apiClient.post(`/customer/estimates/${id}`, { action: 'rejeitar', comment }),
};

// ── History ───────────────────────────────────────────────────────────────────

export const historyApi = {
  list: (vehicleId?: string) =>
    apiClient.get<ServiceHistory[]>('/customer/history', { params: vehicleId ? { vehicle_id: vehicleId } : {} }),
  get: (id: string) => apiClient.get<ServiceHistory>(`/customer/history/${id}`),
};

export const inspectionsApi = {
  get: (id: string) => apiClient.get<InspectionReport>(`/customer/inspections/${id}`),
};

// ── Notifications ─────────────────────────────────────────────────────────────

export const notificationsApi = {
  list: (unreadOnly = false) =>
    apiClient.get<Notification[]>('/customer/notifications', { params: unreadOnly ? { unread: 'true' } : {} }),
  get: (id: string) => apiClient.get<Notification>(`/customer/notifications/${id}`),
  markRead: (id: string) => apiClient.post(`/customer/notifications/${id}/read`),
  markAllRead: () => apiClient.post('/customer/notifications/read-all'),
};

// ── Reminders ─────────────────────────────────────────────────────────────────

export const remindersApi = {
  list: () => apiClient.get<MaintenanceReminder[]>('/customer/reminders'),
};

// ── Web Push ──────────────────────────────────────────────────────────────────

export interface PushSubscriptionPayload {
  endpoint: string;
  keys: { p256dh: string; auth: string };
}

export const pushApi = {
  publicKey: () => apiClient.get<{ enabled: boolean; publicKey: string }>('/customer/push/public-key'),
  subscribe: (sub: PushSubscriptionPayload) => apiClient.post('/customer/push/subscribe', sub),
  unsubscribe: (endpoint: string) => apiClient.post('/customer/push/unsubscribe', { endpoint }),
};

// ── Vehicle Health ────────────────────────────────────────────────────────────

export const healthApi = {
  get: (vehicleId: string) => apiClient.get<VehicleHealth>(`/customer/vehicles/${vehicleId}/health`),
};

// ── QR Code ───────────────────────────────────────────────────────────────────

export const qrCodeApi = {
  get: (vehicleId: string) => apiClient.get<VehicleQRLink>(`/customer/vehicles/${vehicleId}/qr`),
  refresh: (vehicleId: string) => apiClient.post<VehicleQRLink>(`/customer/vehicles/${vehicleId}/qr/refresh`),
};

// ── Documents ─────────────────────────────────────────────────────────────────

export const documentsApi = {
  list: (vehicleId?: string) =>
    apiClient.get<VehicleDocument[]>('/customer/documents', { params: vehicleId ? { vehicle_id: vehicleId } : {} }),
  upload: (data: FormData) => apiClient.post<VehicleDocument>('/customer/documents', data, {
    headers: { 'Content-Type': 'multipart/form-data' },
  }),
  delete: (id: string) => apiClient.delete(`/customer/documents/${id}`),
};

// ── Oficinas (carteira) ───────────────────────────────────────────────────────

export const oficinasApi = {
  /** Oficinas em que o cliente está vinculado (entrou na carteira escaneando um convite). */
  list: () => apiClient.get<OficinaVinculada[]>('/customer/oficinas'),

  /** Usa o código do convite (QR/link que a oficina entrega). Escanear é o consentimento
   *  do cliente para a oficina vê-lo na carteira. Falhas (expirado, revogado...) vêm como
   *  erro HTTP com `detail` em português e `codigo` ('convite_expirado', 'convite_invalido'…). */
  useInvite: (codigo: string) =>
    apiClient.post<ResultadoConvite>('/customer/oficinas/convite', { codigo }),
};
