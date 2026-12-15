import { IMPOSSIBLE, VersionInfo } from '@start9labs/start-sdk'

export const current = VersionInfo.of({
  version: '0.1.0:0',
  releaseNotes: {
    en_US:
      'First version. Takes orders from the storefront, locks the XBT price, gives each order its own address from a watch-only wallet in your node, and tracks the payment to confirmation. Admin screen for orders, stock, shipping and settings.',
    es_ES:
      'Primera versión. Recibe pedidos de la tienda, fija el precio en XBT, da a cada pedido su propia dirección desde un monedero de solo lectura en su nodo y sigue el pago hasta su confirmación. Pantalla de administración para pedidos, existencias, envíos y ajustes.',
    de_DE:
      'Erste Version. Nimmt Bestellungen aus dem Shop entgegen, fixiert den XBT-Preis, gibt jeder Bestellung eine eigene Adresse aus einer Watch-only-Wallet in Ihrem Node und verfolgt die Zahlung bis zur Bestätigung. Admin-Seite für Bestellungen, Bestand, Versand und Einstellungen.',
    pl_PL:
      'Pierwsza wersja. Przyjmuje zamówienia ze sklepu, blokuje cenę w XBT, nadaje każdemu zamówieniu własny adres z portfela tylko do podglądu w Twoim węźle i śledzi płatność aż do potwierdzenia. Ekran administracyjny dla zamówień, stanów magazynowych, wysyłek i ustawień.',
    fr_FR:
      'Première version. Reçoit les commandes de la boutique, fixe le prix en XBT, attribue à chaque commande sa propre adresse depuis un portefeuille en lecture seule dans votre nœud et suit le paiement jusqu’à sa confirmation. Écran d’administration pour les commandes, le stock, les expéditions et les réglages.',
  },
  migrations: {
    up: async ({ effects }) => {},
    down: IMPOSSIBLE,
  },
})
